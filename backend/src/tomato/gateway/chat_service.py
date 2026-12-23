"""ChatService: the steps of one chat request, separate from HTTP.

    1. find the model on the menu (catalog)
    2. find its provider's adapter (registry)
    3. call the adapter (normal or streaming)

Later steps add their work here, in order: routing (5), fallbacks (6), budgets (7),
guardrails (8), traces (9), cache (10). The endpoint stays small and only does HTTP.

SOLID: S (this class runs the request flow; the endpoint handles HTTP; adapters talk to providers),
       D (it receives the catalog and registry from outside, so tests can pass fakes).
"""

import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field

from tomato.gateway.auth import AuthContext
from tomato.gateway.catalog import ModelCatalog, ModelInfo
from tomato.gateway.providers.base import ChatResult, LLMProvider, ProviderError, Usage
from tomato.gateway.providers.registry import ProviderRegistry
from tomato.gateway.schemas import ChatCompletionRequest
from tomato.shared.errors import GatewayError, InvalidRequestError, UpstreamProviderError

# Until Step 5 adds routing policies, unknown model names (including "auto") use this one.
FALLBACK_MODEL_NAME = "groq/gpt-oss-20b"


@dataclass(frozen=True)
class ChatOutcome:
    model: ModelInfo
    result: ChatResult


@dataclass
class StreamHandle:
    """A stream that has already started, and the facts we learn while it flows.

    usage and first_chunk_ms fill in as chunks pass through. Step 7 (budgets) and Step 9 (traces)
    read them when the stream ends.
    """

    model: ModelInfo
    provider: str
    chunks: AsyncIterator[dict]
    usage: Usage = field(default_factory=Usage)
    first_chunk_ms: float | None = None


class ChatService:
    def __init__(self, catalog: ModelCatalog, registry: ProviderRegistry):
        self._catalog = catalog
        self._registry = registry

    async def complete(self, request: ChatCompletionRequest, auth: AuthContext) -> ChatOutcome:
        model, provider = self._pick(request)
        try:
            result = await provider.chat(request.provider_payload(), model.provider_model)
        except ProviderError as error:
            raise self._to_gateway_error(error) from error
        return ChatOutcome(model=model, result=result)

    async def open_stream(self, request: ChatCompletionRequest, auth: AuthContext) -> StreamHandle:
        """Start a stream and wait for its FIRST chunk before returning.

        Why wait? Once the endpoint sends "200 OK" and the first bytes, the status can't change.
        Waiting for the first chunk means a provider that fails straight away (401, 429, 500)
        still produces a proper HTTP error. In Step 6 this is also the point where we can
        still switch to another provider. After the first chunk, we're committed.
        """
        model, provider = self._pick(request)
        started = time.perf_counter()
        upstream = provider.stream(request.provider_payload(), model.provider_model)
        try:
            first = await anext(upstream)
        except StopAsyncIteration:
            first = None
        except ProviderError as error:
            raise self._to_gateway_error(error) from error

        handle = StreamHandle(model=model, provider=provider.name, chunks=upstream)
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

    def _pick(self, request: ChatCompletionRequest) -> tuple[ModelInfo, LLMProvider]:
        model = self._catalog.get(request.model)
        if model is None:
            # Brief: an unknown model name routes by the team's policy. Step 5 replaces this line.
            model = self._catalog.get(FALLBACK_MODEL_NAME)
        provider = self._registry.get(model.provider)
        if provider is None:
            raise UpstreamProviderError(f"Provider '{model.provider}' is not configured on this gateway.")
        return model, provider

    @staticmethod
    def _to_gateway_error(error: ProviderError) -> GatewayError:
        if not error.retryable:
            # Our request was wrong (400/404). Tell the caller, with the provider's reason.
            return InvalidRequestError(f"{error.provider} rejected the request: {error.message}")
        return UpstreamProviderError(f"{error.provider} failed ({error.kind}): {error.message}")
