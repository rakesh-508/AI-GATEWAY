from tomato.gateway.resilience.circuit_breaker import BreakerRegistry, BreakerState, CircuitBreaker


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def breaker():
    clock = FakeClock()
    return CircuitBreaker("groq", failure_threshold=3, cooldown_s=30, clock=clock), clock


def test_starts_closed_and_allows_calls():
    b, _ = breaker()
    assert b.state is BreakerState.CLOSED
    assert b.allow_request()


def test_opens_after_three_failures_in_a_row():
    b, _ = breaker()
    b.record_failure(); b.record_failure()
    assert b.state is BreakerState.CLOSED
    b.record_failure()
    assert b.state is BreakerState.OPEN
    assert not b.allow_request()


def test_a_success_resets_the_count():
    b, _ = breaker()
    b.record_failure(); b.record_failure(); b.record_success(); b.record_failure()
    assert b.state is BreakerState.CLOSED


def test_half_open_after_cooldown_allows_only_one_test_call():
    b, clock = breaker()
    for _ in range(3):
        b.record_failure()

    clock.now += 29
    assert not b.allow_request()        # still cooling down

    clock.now += 1
    assert b.state is BreakerState.HALF_OPEN
    assert b.allow_request()            # the one test call
    assert not b.allow_request()        # everyone else still skips


def test_test_call_success_closes_it():
    b, clock = breaker()
    for _ in range(3):
        b.record_failure()
    clock.now += 30
    b.allow_request()

    b.record_success()

    assert b.state is BreakerState.CLOSED
    assert b.allow_request()


def test_test_call_failure_opens_it_again_for_a_new_cooldown():
    b, clock = breaker()
    for _ in range(3):
        b.record_failure()
    clock.now += 30
    b.allow_request()

    b.record_failure()

    assert b.state is BreakerState.OPEN
    clock.now += 29
    assert not b.allow_request()
    clock.now += 1
    assert b.allow_request()


def test_registry_keeps_one_breaker_per_provider():
    registry = BreakerRegistry(failure_threshold=1)
    registry.get("groq").record_failure()

    assert registry.get("groq").state is BreakerState.OPEN
    assert registry.get("gemini").state is BreakerState.CLOSED
    assert registry.get("groq") is registry.get("groq")
