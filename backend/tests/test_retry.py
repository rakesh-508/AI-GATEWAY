import asyncio

import pytest

from tests.fakes import FakeProvider
from tomato.gateway.providers.base import ProviderError
from tomato.gateway.resilience.retry import RetryingProvider, RetryPolicy


def error(kind: str) -> ProviderError:
    retryable = kind != "bad_request"
    return ProviderError("groq", kind, status_code=None, retryable=retryable, kind=kind)


class FlakyProvider(FakeProvider):
    """Fails the first `failures` calls with `kind`, then works."""

    def __init__(self, failures: int, kind: str = "server_error"):
        super().__init__("groq", reply="ok after retry")
        self.failures, self.kind, self.count = failures, kind, 0

    async def chat(self, payload, model):
        self.count += 1
        if self.count <= self.failures:
            raise error(self.kind)
        return await super().chat(payload, model)

    async def stream(self, payload, model):
        self.count += 1
        if self.count <= self.failures:
            raise error(self.kind)
        async for chunk in super().stream(payload, model):
            yield chunk


def retrying(inner, waits):
    async def fake_sleep(seconds):
        waits.append(seconds)
    return RetryingProvider(inner, RetryPolicy(max_attempts=3), sleep=fake_sleep)


async def test_server_error_is_retried_then_succeeds():
    waits, flaky = [], FlakyProvider(failures=2)

    result = await retrying(flaky, waits).chat({}, "m")

    assert result.body["choices"][0]["message"]["content"] == "ok after retry"
    assert flaky.count == 3
    assert len(waits) == 2


async def test_backoff_grows_and_has_jitter():
    policy = RetryPolicy(base_delay_s=0.2, max_delay_s=2.0)

    first = [policy.delay_s(1) for _ in range(50)]
    second = [policy.delay_s(2) for _ in range(50)]

    assert all(0.1 <= d <= 0.2 for d in first)     # 0.2 s × 50–100%
    assert all(0.2 <= d <= 0.4 for d in second)    # doubled
    assert len(set(first)) > 1                     # random, not identical


# timeout: the user already waited the full timeout once; a healthy model is one step away
@pytest.mark.parametrize("kind", ["rate_limited", "bad_request", "timeout"])
async def test_429_400_and_timeouts_are_not_retried(kind):
    waits, flaky = [], FlakyProvider(failures=1, kind=kind)

    with pytest.raises(ProviderError):
        await retrying(flaky, waits).chat({}, "m")

    assert flaky.count == 1
    assert waits == []


async def test_gives_up_after_max_attempts():
    waits, flaky = [], FlakyProvider(failures=10)

    with pytest.raises(ProviderError):
        await retrying(flaky, waits).chat({}, "m")

    assert flaky.count == 3


async def test_a_timed_out_stream_is_not_retried():
    waits, flaky = [], FlakyProvider(failures=1, kind="timeout")

    with pytest.raises(ProviderError):
        [c async for c in retrying(flaky, waits).stream({}, "m")]

    assert flaky.count == 1 and waits == []


async def test_time_lost_on_a_failed_try_is_reported():
    class SlowThenOk(FlakyProvider):
        async def chat(self, payload, model):
            if self.count < self.failures:
                await asyncio.sleep(0.1)
            return await super().chat(payload, model)

    retried = await retrying(SlowThenOk(failures=1), []).chat({}, "m")
    first_time = await retrying(FlakyProvider(failures=0), []).chat({}, "m")

    assert retried.failed_wait_ms >= 50   # (timers can fire early) so the trace can count it as provider time, not ours
    assert first_time.failed_wait_ms == 0


async def test_stream_retries_before_first_chunk():
    waits, flaky = [], FlakyProvider(failures=1)

    chunks = [c async for c in retrying(flaky, waits).stream({}, "m")]

    assert flaky.count == 2
    assert chunks[0]["choices"][0]["delta"]["content"] == "ok"
