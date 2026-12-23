"""ChatService: the steps of one chat request, separate from HTTP.

    1. ask the router for a plan (an ordered list of models)
    2. find the first model's provider adapter (registry)
    3. call the adapter (normal or streaming)
    4. record how long it took (feeds the "fastest" policy)

Later steps add their work here, in order: fallbacks (6), budgets (7), guardrails (8),
traces (9), cache (10). The endpoint stays small and only does HTTP.

SOLID: S (this class runs the request flow; the endpoint handles HTTP; adapters talk to providers),
       D (it receives the router, registry and latency tracker from outside, so tests can pass fakes).
"""

import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field

from tomato.gateway.auth import AuthContext
from tomato.gateway.catalog import ModelInfo
from tomato.gateway.providers.base import ChatResult, LLMProvider, ProviderError, Usage
from tomato.gateway.providers.registry import ProviderRegistry
from tomato.gateway.routing.latency import LatencyTracker
from tomato.gateway.routing.router import RoutePlan, Router
from tomato.gateway.schemas import ChatCompletionRequest
from tomato.shared.errors import GatewayError, InvalidRequestError, UpstreamProviderError


@dataclass(frozen=True)
class ChatOutcome:
    model: ModelInfo
    plan: RoutePlan
    result: ChatResult


@dataclass
class StreamHandle:
    """A stream that has already started, and the facts we learn while it flows.

    usage and first_chunk_ms fill in as chunks pass through. Step 7 (budgets) and Step 9 (traces)
    read them when the stream ends.
    """

    model: ModelInfo
    plan: RoutePlan
    provider: str
    chunks: AsyncIterator[dict]
    usage: Usage = field(default_factory=Usage)
    first_chunk_ms: float | None = None


class ChatService:
    def __init__(self, router: Router, registry: ProviderRegistry, latency: LatencyTracker):
        self._router = router
        self._registry = registry
        self._latency = latency

    async def complete(self, request: ChatCompletionRequest, auth: AuthContext) -> ChatOutcome:
        plan, model, provider = self._pick(request, auth)
        try:
            result = await provider.chat(request.provider_payload(), model.provider_model)
        except ProviderError as error:
            raise self._to_gateway_error(error) from error
        self._latency.record(model.name, result.latency_ms)
        return ChatOutcome(model=model, plan=plan, result=result)

    async def open_stream(self, request: ChatCompletionRequest, auth: AuthContext) -> StreamHandle:
        """Start a stream and wait for its FIRST chunk before returning.

        Why wait? Once the endpoint sends "200 OK" and the first bytes, the status can't change.
        Waiting for the first chunk means a provider that fails straight away (401, 429, 500)
        still produces a proper HTTP error. In Step 6 this is also the point where we can
        still switch to another provider. After the first chunk, we're committed.
        """
        plan, model, provider = self._pick(request, auth)
        started = time.perf_counter()
        upstream = provider.stream(request.provider_payload(), model.provider_model)
        try:
            first = await anext(upstream)
        except StopAsyncIteration:
            first = None
        except ProviderError as error:
            raise self._to_gateway_error(error) from error

        handle = StreamHandle(model=model, plan=plan, provider=provider.name, chunks=upstream)
        handle.first_chunk_ms = (time.perf_counter() - started) * 1000
        handle.chunks = self._watch(handle, first, upstream)
        return handle

    async def _watch(self, handle: StreamHandle, first: dict | None, upstream: AsyncIterator[dict]):
        """Pass every chunk on unchanged, and note the token usage when it goes by."""
        if first is not None:
            self._note_usage(handle, first)
            yield first
        async for chunk in upstream:
            self._note_usage(handle, chunk)
            yield chunk

    @staticmethod
    def _note_usage(handle: StreamHandle, chunk: dict) -> None:
        usage = chunk.get("usage")
        if usage:
            handle.usage = Usage(int(usage.get("prompt_tokens") or 0), int(usage.get("completion_tokens") or 0))

    def _pick(self, request: ChatCompletionRequest, auth: AuthContext) -> tuple[RoutePlan, ModelInfo, LLMProvider]:
        plan = self._router.plan(request.model, team_policy=auth.routing_policy)
        model = plan.candidates[0]  # Step 6: try the next candidates when this one fails
        return plan, model, self._registry.get(model.provider)

    @staticmethod
    def _to_gateway_error(error: ProviderError) -> GatewayError:
        if not error.retryable:
            # Our request was wrong (400/404). Tell the caller, with the provider's reason.
            return InvalidRequestError(f"{error.provider} rejected the request: {error.message}")
        return UpstreamProviderError(f"{error.provider} failed ({error.kind}): {error.message}")
