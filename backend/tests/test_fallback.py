"""Fallback, chaos header and circuit breaker, through the real gateway with fake providers."""

from tests.fakes import FakeProvider
from tomato.gateway.providers.base import ProviderError
from tomato.gateway.resilience.chaos import parse_failing_providers

HELLO = {"messages": [{"role": "user", "content": "hi"}]}


def ask(client, key, model="groq/gpt-oss-20b", chaos=None, stream=False):
    headers = {"Authorization": f"Bearer {key}"}
    if chaos:
        headers["X-Tomato-Chaos"] = chaos
    return client.post("/v1/chat/completions", headers=headers, json={"model": model, "stream": stream, **HELLO})


def down(fake: FakeProvider, kind="server_error", status=503):
    fake.fail_with = ProviderError(fake.name, f"{fake.name} is down", status_code=status, retryable=kind != "bad_request", kind=kind)


# --- chaos header (brief requirement) ---

def test_chaos_fail_provider_still_succeeds_via_fallback(client, api_key, fake_providers):
    response = ask(client, api_key, chaos="fail-provider=groq")

    assert response.status_code == 200
    assert response.headers["X-Tomato-Provider"] == "gemini"
    assert response.headers["X-Tomato-Fallback"] == "true"
    assert "groq/gpt-oss-20b=chaos" in response.headers["X-Tomato-Attempts"]
    assert fake_providers["groq"].calls == []  # chaos: the provider was never even called


def test_chaos_works_for_streams_too(client, api_key):
    response = ask(client, api_key, chaos="fail-provider=groq", stream=True)

    assert response.status_code == 200
    assert response.headers["X-Tomato-Provider"] == "gemini"
    assert '"content": "hello"' in response.text and '"content": " gemini"' in response.text


def test_chaos_does_not_trip_the_circuit_breaker(client, api_key):
    for _ in range(5):
        ask(client, api_key, chaos="fail-provider=groq")

    assert ask(client, api_key).headers["X-Tomato-Provider"] == "groq"  # groq still used without chaos
    assert client.get("/healthz").json()["breakers"].get("groq", {}).get("state", "closed") == "closed"


def test_chaos_on_every_provider_gives_clear_error(client, api_key):
    response = ask(client, api_key, chaos="fail-provider=groq,gemini")

    assert response.status_code == 502
    assert "No provider is available" in response.json()["error"]["message"]


def test_parse_chaos_header():
    assert parse_failing_providers(None) == frozenset()
    assert parse_failing_providers("fail-provider=groq") == {"groq"}
    assert parse_failing_providers("fail-provider=Groq, gemini") == {"groq", "gemini"}
    assert parse_failing_providers("something-else=1; fail-provider=gemini") == {"gemini"}


# --- real failures ---

def test_provider_outage_falls_back_to_next_model(client, api_key, fake_providers):
    down(fake_providers["groq"])

    response = ask(client, api_key)

    assert response.status_code == 200
    assert response.headers["X-Tomato-Provider"] == "gemini"
    # groq: both groq models tried (each with 1 retry) before gemini
    assert response.headers["X-Tomato-Attempts"].startswith("groq/gpt-oss-20b=server_error; groq/gpt-oss-120b=server_error")


def test_rate_limited_provider_is_not_retried_but_falls_back(client, api_key, fake_providers):
    down(fake_providers["groq"], kind="rate_limited", status=429)

    response = ask(client, api_key, model="groq/gpt-oss-120b")

    assert response.status_code == 200
    assert len(fake_providers["groq"].calls) == 2  # 120b once, 20b once: no retries on 429


def test_server_error_is_retried_once_on_the_same_model(client, api_key, fake_providers):
    down(fake_providers["groq"])

    ask(client, api_key, model="groq/gpt-oss-120b")

    models_called = [model for _, model in fake_providers["groq"].calls]
    assert models_called.count("openai/gpt-oss-120b") == 2  # 1 try + 1 retry


def test_circuit_breaker_opens_and_then_skips_the_provider(client, api_key, fake_providers):
    down(fake_providers["groq"])
    ask(client, api_key)  # 2 groq models fail → 2 failures recorded
    ask(client, api_key)  # 3rd failure → breaker opens

    calls_before = len(fake_providers["groq"].calls)
    response = ask(client, api_key)

    assert client.get("/healthz").json()["breakers"]["groq"]["state"] == "open"
    assert "groq/gpt-oss-20b=breaker_open" in response.headers["X-Tomato-Attempts"]
    assert len(fake_providers["groq"].calls) == calls_before  # groq skipped instantly, not called
    assert response.headers["X-Tomato-Provider"] == "gemini"


def test_request_rejected_by_one_provider_tries_the_next(client, api_key, fake_providers):
    down(fake_providers["groq"], kind="bad_request", status=400)

    response = ask(client, api_key)

    assert response.status_code == 200
    assert response.headers["X-Tomato-Provider"] == "gemini"
