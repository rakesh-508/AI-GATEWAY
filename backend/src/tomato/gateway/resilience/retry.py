"""Retry with exponential backoff and jitter.

Pattern: Decorator. RetryingProvider wraps any LLMProvider and looks exactly like one
(same chat() and stream()), but retries the wrapped provider on brief failures.
The wrapped adapter (Groq, Gemini) does not change. That's O in SOLID.

Which failures are retried:
    server_error (5xx), network            → yes: often a brief hiccup, and it fails fast
    timeout                                → no: the user already waited the full timeout (30 s). Trying the same
                                             slow model again doubles that; the fallback tries another model now
    rate_limited (429)                     → no: hammering a rate-limited provider makes it worse,
                                             so the fallback (Piece 25) moves to another provider
    bad_request (400/404)                  → no: our request is wrong, it would fail again
"""

import asyncio
import random
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, replace

from tomato.gateway.providers.base import ChatResult, LLMProvider, ProviderError

RETRYABLE_KINDS = {"server_error", "network"}


@dataclass(frozen=True)
class RetryPolicy:
    max_attempts: int = 2       # 1 normal try + 1 retry. More would delay the fallback to a healthy provider.
    base_delay_s: float = 0.2   # wait before retry 1; it doubles each time
    max_delay_s: float = 2.0    # never wait longer than this

    def should_retry(self, error: ProviderError, attempt: int) -> bool:
        return error.kind in RETRYABLE_KINDS and attempt < self.max_attempts

    def delay_s(self, attempt: int) -> float:
        """Exponential backoff with jitter: about 0.2 s, 0.4 s, 0.8 s..., each times a random 50–100%."""
        backoff = min(self.max_delay_s, self.base_delay_s * (2 ** (attempt - 1)))
        return backoff * random.uniform(0.5, 1.0)


class RetryingProvider(LLMProvider):
    def __init__(
        self,
        inner: LLMProvider,
        policy: RetryPolicy | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,  # tests pass a fake sleep, so they don't wait
    ):
        self._inner = inner
        self._policy = policy or RetryPolicy()
        self._sleep = sleep
        self.name = inner.name

    @property
    def inner(self) -> LLMProvider:
        """The adapter without retries (shadow traffic makes ONE try: it must stay light)."""
        return self._inner

    async def chat(self, payload: dict, model: str) -> ChatResult:
        attempt = 1
        started = time.perf_counter()
        failed_wait_ms = 0.0
        while True:
            try:
                result = await self._inner.chat(payload, model)
                return replace(result, failed_wait_ms=failed_wait_ms) if failed_wait_ms else result
            except ProviderError as error:
                if not self._policy.should_retry(error, attempt):
                    raise
                await self._sleep(self._policy.delay_s(attempt))
                attempt += 1
                failed_wait_ms = (time.perf_counter() - started) * 1000

    async def stream(self, payload: dict, model: str) -> AsyncIterator[dict]:
        """Retries only BEFORE the first chunk. After that the app has already received
        part of the answer, and starting again would show it twice."""
        attempt = 1
        while True:
            upstream = self._inner.stream(payload, model)
            try:
                first = await anext(upstream)
                break
            except StopAsyncIteration:
                return
            except ProviderError as error:
                if not self._policy.should_retry(error, attempt):
                    raise
                await self._sleep(self._policy.delay_s(attempt))
                attempt += 1

        yield first
        async for chunk in upstream:
            yield chunk

    async def aclose(self) -> None:
        await self._inner.aclose()
