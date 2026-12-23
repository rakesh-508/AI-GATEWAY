"""Circuit breaker: stop calling a provider that keeps failing, then test it again later.

Like a fuse box: too many failures "trip" it, and the gateway skips that provider straight away
instead of making every user wait for a timeout.

    CLOSED     normal. Calls go through; failures in a row are counted.
       │  failure_threshold failures in a row
       ▼
    OPEN       blocked. allow_request() says no, so the fallback uses the next model immediately.
       │  cooldown_s passes
       ▼
    HALF_OPEN  ONE test call is allowed through.
               success → CLOSED (counter reset)     failure → OPEN again (cooldown restarts)

Pattern: State. The breaker behaves differently depending on its current state.
One breaker per provider, kept in memory (per gateway process). It's fast, and if the process restarts
it simply starts CLOSED and learns again.

What the CALLER should report as a failure: 5xx, timeout, network, 429.
Not 400/404 (our own mistake) and not chaos-header failures (fake, for one request only).
"""

import time
from collections.abc import Callable
from enum import Enum


class BreakerState(str, Enum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


class CircuitBreaker:
    def __init__(
        self,
        name: str,
        *,
        failure_threshold: int = 3,
        cooldown_s: float = 30.0,
        clock: Callable[[], float] = time.monotonic,  # tests pass a fake clock to "jump ahead" in time
    ):
        self.name = name
        self._failure_threshold = failure_threshold
        self._cooldown_s = cooldown_s
        self._clock = clock

        self._state = BreakerState.CLOSED
        self._failures_in_a_row = 0
        self._opened_at = 0.0
        self._probe_in_flight = False  # in HALF_OPEN, is the one test call already running?

    @property
    def state(self) -> BreakerState:
        # OPEN turns into HALF_OPEN by itself once the cooldown has passed.
        if self._state is BreakerState.OPEN and self._clock() - self._opened_at >= self._cooldown_s:
            self._state = BreakerState.HALF_OPEN
            self._probe_in_flight = False
        return self._state

    def allow_request(self) -> bool:
        """Ask before calling the provider. False means: skip it, use the next model."""
        state = self.state
        if state is BreakerState.CLOSED:
            return True
        if state is BreakerState.HALF_OPEN and not self._probe_in_flight:
            self._probe_in_flight = True  # this caller is the one test call
            return True
        return False

    def record_success(self) -> None:
        self._state = BreakerState.CLOSED
        self._failures_in_a_row = 0
        self._probe_in_flight = False

    def record_failure(self) -> None:
        if self.state is BreakerState.HALF_OPEN:
            self._trip()  # the test call failed: still broken
            return
        self._failures_in_a_row += 1
        if self._failures_in_a_row >= self._failure_threshold:
            self._trip()

    def _trip(self) -> None:
        self._state = BreakerState.OPEN
        self._opened_at = self._clock()
        self._probe_in_flight = False

    def snapshot(self) -> dict:
        """For debugging and the dashboard."""
        return {"state": self.state.value, "failures_in_a_row": self._failures_in_a_row}


class BreakerRegistry:
    """One breaker per provider name, created the first time it's needed."""

    def __init__(self, **breaker_options):
        self._options = breaker_options
        self._breakers: dict[str, CircuitBreaker] = {}

    def get(self, provider: str) -> CircuitBreaker:
        if provider not in self._breakers:
            self._breakers[provider] = CircuitBreaker(provider, **self._options)
        return self._breakers[provider]

    def snapshot(self) -> dict[str, dict]:
        return {name: breaker.snapshot() for name, breaker in self._breakers.items()}
