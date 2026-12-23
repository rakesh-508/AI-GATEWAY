"""ChatService: the steps of one chat request, separate from HTTP.

    0. checks   → rate limit, budget, guardrails... any one can stop the request (Chain of Responsibility)
    1. router   → an ordered list of candidate models (Step 5)
    2. fallback → try them in order, skipping chaos-failed and breaker-blocked providers,
                  with retries inside each provider call (Step 6)

Later steps add their work here: guardrails (8), traces (9), cache (10).
The endpoint stays small and only does HTTP.

SOLID: S (this class runs the request flow; FallbackRunner picks the next model; adapters talk to providers),
       D (it receives the router and fallback runner from outside, so tests can pass fakes).
"""

from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from decimal import Decimal

from tomato.gateway.auth import AuthContext
from tomato.gateway.catalog import ModelInfo
from tomato.gateway.limits.budget import UsageMeter
from tomato.gateway.limits.checks import PreCallCheck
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
    cost_inr: Decimal = Decimal(0)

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
    def __init__(
        self,
        router: Router,
        fallback: FallbackRunner,
        checks: list[PreCallCheck] | None = None,
        meter: UsageMeter | None = None,
    ):
        self._router = router
        self._fallback = fallback
        self._checks = checks or []
        self._meter = meter

    async def _run_checks(self, request: ChatCompletionRequest, auth: AuthContext) -> None:
        for check in self._checks:
            await check.check(request, auth)

    async def complete(
        self, request: ChatCompletionRequest, auth: AuthContext, failing: frozenset[str] = frozenset()
    ) -> ChatOutcome:
        await self._run_checks(request, auth)
        plan = self._router.plan(request.model, team_policy=auth.routing_policy)
        model, result, attempts = await self._fallback.chat(plan.candidates, request.provider_payload(), failing)
        cost = model.cost_inr(result.usage)  # the price of the model that REALLY answered
        await self._charge(auth, cost, result.usage.total_tokens)
        return ChatOutcome(model=model, plan=plan, result=result, attempts=attempts, cost_inr=cost)

    async def open_stream(
        self, request: ChatCompletionRequest, auth: AuthContext, failing: frozenset[str] = frozenset()
    ) -> StreamHandle:
        """Returns once a model has sent its FIRST chunk.

        Before that point we can still fall back to another model, and errors are still normal HTTP errors.
        After it, the "200 OK" goes out and we're committed to this model.
        """
        await self._run_checks(request, auth)
        plan = self._router.plan(request.model, team_policy=auth.routing_policy)
        start = await self._fallback.open_stream(plan.candidates, request.provider_payload(), failing)
        handle = StreamHandle(
            model=start.model, plan=plan, provider=start.provider,
            attempts=start.attempts, first_chunk_ms=start.first_chunk_ms,
        )
        handle.chunks = self._watch(handle, auth, start.first_chunk, start.rest)
        return handle

    async def _watch(self, handle: StreamHandle, auth: AuthContext, first: dict | None, rest: AsyncIterator[dict]):
        """Pass every chunk on unchanged, note the token usage as it goes by, and charge at the end."""
        try:
            if first is not None:
                self._note_usage(handle, first)
                yield first
            async for chunk in rest:
                self._note_usage(handle, chunk)
                yield chunk
        except ProviderError:
            self._fallback.report_mid_stream_failure(handle.provider)
            raise
        finally:
            # Runs when the stream ends: normally, on error, or if the app disconnects.
            # We charge whatever usage the provider reported, so a broken stream is still paid for.
            await self._charge(auth, handle.model.cost_inr(handle.usage), handle.usage.total_tokens)

    async def _charge(self, auth: AuthContext, cost: Decimal, tokens: int) -> None:
        if self._meter is not None:
            await self._meter.charge(auth.team_id, cost, tokens)

    @staticmethod
    def _note_usage(handle: StreamHandle, chunk: dict) -> None:
        usage = chunk.get("usage")
        if usage:
            handle.usage = Usage.from_openai(usage)  # keep the LATEST value (Gemini sends running totals)
