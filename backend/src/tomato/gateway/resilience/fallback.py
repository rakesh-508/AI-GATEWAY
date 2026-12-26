"""Fallback: walk down the router's ranked list until one model answers.

For each candidate model, in order:
    provider failing because of the chaos header?  → skip       (outcome "chaos")
    provider's circuit breaker OPEN?                → skip       (outcome "breaker_open")
    call it (retries happen inside RetryingProvider)
        success                                     → done       (outcome "ok")
        failure                                     → next model (outcome = error kind)

Why fall back even on a 4xx? A 4xx can be specific to one provider (an unsupported parameter, a
revoked key, a renamed model). Only if EVERY provider rejects the request is it really the caller's
fault, and then we return 400.

Which outcomes reach the circuit breaker:
    5xx, timeout, network, 429  → record_failure  (the provider is struggling)
    4xx (bad_request)           → record_success  (the provider is up and answering; it just disliked the request)
    chaos                       → nothing         (fake, for one request only)

SOLID: S (this class only decides "which model next"; ChatService runs the request; adapters talk HTTP).
"""

import time
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass, field

from tomato.gateway.catalog import ModelInfo
from tomato.gateway.providers.base import ChatResult, LLMProvider, ProviderError
from tomato.gateway.providers.registry import ProviderRegistry
from tomato.gateway.resilience.circuit_breaker import BreakerRegistry
from tomato.gateway.routing.latency import LatencyTracker
from tomato.shared.errors import GatewayError, InvalidRequestError, UpstreamProviderError

OK = "ok"
CHAOS = "chaos"
BREAKER_OPEN = "breaker_open"


@dataclass(frozen=True)
class Attempt:
    model: str
    outcome: str  # ok | chaos | breaker_open | server_error | timeout | network | rate_limited | bad_request
    # Time lost waiting for calls that failed. It is the provider's time, not gateway overhead.
    failed_wait_ms: float = field(default=0.0, compare=False)

    def __str__(self) -> str:
        return f"{self.model}={self.outcome}"


@dataclass
class StreamStart:
    model: ModelInfo
    provider: str
    first_chunk: dict | None
    rest: AsyncIterator[dict]
    attempts: list[Attempt]
    first_chunk_ms: float


class FallbackRunner:
    def __init__(self, registry: ProviderRegistry, breakers: BreakerRegistry, latency: LatencyTracker):
        self._registry = registry
        self._breakers = breakers
        self._latency = latency

    async def chat(
        self, candidates: list[ModelInfo], payload: dict, failing: frozenset[str]
    ) -> tuple[ModelInfo, ChatResult, list[Attempt]]:
        attempts: list[Attempt] = []
        errors: list[ProviderError] = []
        for model, provider in self._usable(candidates, failing, attempts):
            started = time.perf_counter()
            try:
                result = await provider.chat(payload, model.provider_model)
            except ProviderError as error:
                self._failed(model, error, attempts, errors, started)
                continue
            self._succeeded(model, attempts, result.failed_wait_ms)
            self._latency.record(model.name, result.latency_ms)
            return model, result, attempts
        raise self._all_failed(errors, attempts)

    async def open_stream(self, candidates: list[ModelInfo], payload: dict, failing: frozenset[str]) -> StreamStart:
        """Same walk, but "success" means: the first chunk arrived. After that we're committed to this model."""
        attempts: list[Attempt] = []
        errors: list[ProviderError] = []
        for model, provider in self._usable(candidates, failing, attempts):
            started = time.perf_counter()
            upstream = provider.stream(payload, model.provider_model)
            try:
                first = await anext(upstream)
            except StopAsyncIteration:
                first = None
            except ProviderError as error:
                self._failed(model, error, attempts, errors, started)
                continue
            self._succeeded(model, attempts)  # retries before the first chunk are already in first_chunk_ms
            return StreamStart(model, provider.name, first, upstream, attempts, (time.perf_counter() - started) * 1000)
        raise self._all_failed(errors, attempts)

    def report_mid_stream_failure(self, provider: str) -> None:
        """A stream broke after it started. Too late to fall back, but the breaker should know."""
        self._breakers.get(provider).record_failure()

    # ---- helpers ----

    def _usable(
        self, candidates: list[ModelInfo], failing: frozenset[str], attempts: list[Attempt]
    ) -> Iterator[tuple[ModelInfo, LLMProvider]]:
        """Yields the candidates we may call, one at a time, noting the ones we skip.
        It's a generator, so the breaker is only asked about a model when we actually reach it."""
        for model in candidates:
            if model.provider in failing:
                attempts.append(Attempt(model.name, CHAOS))
                continue
            if not self._breakers.get(model.provider).allow_request():
                attempts.append(Attempt(model.name, BREAKER_OPEN))
                continue
            provider = self._registry.get(model.provider)
            if provider is not None:
                yield model, provider

    def _succeeded(self, model: ModelInfo, attempts: list[Attempt], failed_wait_ms: float = 0.0) -> None:
        self._breakers.get(model.provider).record_success()
        attempts.append(Attempt(model.name, OK, failed_wait_ms))

    def _failed(self, model: ModelInfo, error: ProviderError, attempts: list[Attempt], errors: list[ProviderError],
                started: float) -> None:
        breaker = self._breakers.get(model.provider)
        if error.kind == "bad_request":
            breaker.record_success()  # the provider answered; it's up
        else:
            breaker.record_failure()
        attempts.append(Attempt(model.name, error.kind, (time.perf_counter() - started) * 1000))
        errors.append(error)

    @staticmethod
    def _all_failed(errors: list[ProviderError], attempts: list[Attempt]) -> GatewayError:
        tried = "; ".join(str(a) for a in attempts)
        if errors and all(e.kind == "bad_request" for e in errors):
            return InvalidRequestError(f"Every provider rejected the request. First reason: {errors[0].message} [{tried}]")
        if not errors:
            return UpstreamProviderError(f"No provider is available right now. [{tried}]")
        return UpstreamProviderError(f"All providers failed. Last error: {errors[-1].message} [{tried}]")
