"""ChatService: the steps of one chat request, separate from HTTP.

    1. router   → an ordered list of candidate models (Step 5)
    2. fallback → try them in order, skipping chaos-failed and breaker-blocked providers,
                  with retries inside each provider call (Step 6)

Later steps add their work here, in order: budgets (7), guardrails (8), traces (9), cache (10).
The endpoint stays small and only does HTTP.

SOLID: S (this class runs the request flow; FallbackRunner picks the next model; adapters talk to providers),
       D (it receives the router and fallback runner from outside, so tests can pass fakes).
"""

from collections.abc import AsyncIterator
from dataclasses import dataclass, field

from tomato.gateway.auth import AuthContext
from tomato.gateway.catalog import ModelInfo
from tomato.gateway.providers.base import ChatResult, ProviderError, Usage
from tomato.gateway.resilience.fallback import Attempt, FallbackRunner
from tomato.gateway.routing.router import RoutePlan, Router
from tomato.gateway.schemas import ChatCompletionRequest


@dataclass(frozen=True)
class ChatOutcome:
    model: ModelInfo
    plan: RoutePlan
    result: ChatResult
    attempts: list[Attempt]

    @property
    def fell_back(self) -> bool:
        return len(self.attempts) > 1


@dataclass
class StreamHandle:
    """A stream that has already started, and the facts we learn while it flows.

    usage fills in as chunks pass through. Step 7 (budgets) and Step 9 (traces) read it when the stream ends.
    """

    model: ModelInfo
    plan: RoutePlan
    provider: str
    attempts: list[Attempt]
    first_chunk_ms: float
    chunks: AsyncIterator[dict] | None = None
    usage: Usage = field(default_factory=Usage)

    @property
    def fell_back(self) -> bool:
        return len(self.attempts) > 1


class ChatService:
    def __init__(self, router: Router, fallback: FallbackRunner):
        self._router = router
        self._fallback = fallback

    async def complete(
        self, request: ChatCompletionRequest, auth: AuthContext, failing: frozenset[str] = frozenset()
    ) -> ChatOutcome:
        plan = self._router.plan(request.model, team_policy=auth.routing_policy)
        model, result, attempts = await self._fallback.chat(plan.candidates, request.provider_payload(), failing)
        return ChatOutcome(model=model, plan=plan, result=result, attempts=attempts)

    async def open_stream(
        self, request: ChatCompletionRequest, auth: AuthContext, failing: frozenset[str] = frozenset()
    ) -> StreamHandle:
        """Returns once a model has sent its FIRST chunk.

        Before that point we can still fall back to another model, and errors are still normal HTTP errors.
        After it, the "200 OK" goes out and we're committed to this model.
        """
        plan = self._router.plan(request.model, team_policy=auth.routing_policy)
        start = await self._fallback.open_stream(plan.candidates, request.provider_payload(), failing)
        handle = StreamHandle(
            model=start.model, plan=plan, provider=start.provider,
            attempts=start.attempts, first_chunk_ms=start.first_chunk_ms,
        )
        handle.chunks = self._watch(handle, start.first_chunk, start.rest)
        return handle

    async def _watch(self, handle: StreamHandle, first: dict | None, rest: AsyncIterator[dict]):
        """Pass every chunk on unchanged, and note the token usage when it goes by."""
        if first is not None:
            self._note_usage(handle, first)
            yield first
        try:
            async for chunk in rest:
                self._note_usage(handle, chunk)
                yield chunk
        except ProviderError:
            self._fallback.report_mid_stream_failure(handle.provider)
            raise

    @staticmethod
    def _note_usage(handle: StreamHandle, chunk: dict) -> None:
        usage = chunk.get("usage")
        if usage:
            handle.usage = Usage(int(usage.get("prompt_tokens") or 0), int(usage.get("completion_tokens") or 0))
