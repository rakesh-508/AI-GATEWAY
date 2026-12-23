import json

from tomato.gateway.providers.base import ProviderError

HELLO = {"messages": [{"role": "user", "content": "hi"}]}


def auth(key: str) -> dict:
    return {"Authorization": f"Bearer {key}"}


def read_sse(response) -> list:
    """Split an SSE body into its events: parsed JSON dicts, plus the string '[DONE]'."""
    events = []
    for line in response.text.splitlines():
        if line.startswith("data: "):
            data = line[len("data: "):]
            events.append(data if data == "[DONE]" else json.loads(data))
    return events


def stream(client, key, **extra):
    body = {"model": "groq/gpt-oss-20b", "stream": True, **HELLO, **extra}
    return client.post("/v1/chat/completions", headers=auth(key), json=body)


def test_stream_sends_sse_chunks_and_done(client, api_key):
    response = stream(client, api_key)

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    events = read_sse(response)
    assert events[-1] == "[DONE]"
    text = "".join(e["choices"][0]["delta"].get("content", "") for e in events[:-1] if e.get("choices"))
    assert text == "hello from fake groq"


def test_chunks_carry_our_model_name(client, api_key):
    events = read_sse(stream(client, api_key))

    assert all(e["model"] == "groq/gpt-oss-20b" for e in events if isinstance(e, dict))


def test_usage_chunk_hidden_unless_app_asked(client, api_key):
    without = read_sse(stream(client, api_key))
    with_usage = read_sse(stream(client, api_key, stream_options={"include_usage": True}))

    assert not any(isinstance(e, dict) and "usage" in e for e in without)
    assert with_usage[-2]["usage"]["total_tokens"] == 14


def test_running_usage_totals_are_replaced_not_added(client, api_key, fake_providers):
    """Gemini sends usage on every chunk as a running total (14, 30, 54, 76). The total is the LAST one."""

    async def gemini_like_stream(payload, model):
        for total in (4, 20, 66):
            yield {"choices": [{"index": 0, "delta": {"content": "x"}}], "usage": {"prompt_tokens": 10, "completion_tokens": total}}

    fake_providers["groq"].stream = gemini_like_stream
    events = read_sse(stream(client, api_key))

    # the app didn't ask for usage, so it is removed from every chunk
    assert not any(isinstance(e, dict) and "usage" in e for e in events)


async def test_stream_handle_keeps_the_last_usage_total():
    from tests.fakes import FakeProvider
    from tomato.gateway.catalog import DEFAULT_MODELS, ModelCatalog
    from tomato.gateway.chat_service import ChatService
    from tomato.gateway.providers.registry import ProviderRegistry
    from tomato.gateway.resilience.circuit_breaker import BreakerRegistry
    from tomato.gateway.resilience.fallback import FallbackRunner
    from tomato.gateway.routing.latency import LatencyTracker
    from tomato.gateway.routing.policies import build_policies
    from tomato.gateway.routing.router import Router
    from tomato.gateway.schemas import ChatCompletionRequest

    fake = FakeProvider("groq")

    async def gemini_like_stream(payload, model):
        for total in (4, 20, 66):
            yield {"choices": [{"index": 0, "delta": {"content": "x"}}], "usage": {"prompt_tokens": 10, "completion_tokens": total}}

    fake.stream = gemini_like_stream
    catalog, registry, latency = ModelCatalog(DEFAULT_MODELS), ProviderRegistry([fake]), LatencyTracker()
    service = ChatService(Router(catalog, registry, build_policies(latency)), FallbackRunner(registry, BreakerRegistry(), latency))
    from tomato.gateway.auth import AuthContext
    from tomato.gateway.context import RequestContext
    auth = AuthContext(team_id=None, team_name="t", api_key_id=None, rpm_limit=60, budget_inr=None,
                       token_budget=None, blocked_topics=(), routing_policy="cheapest")
    ctx = RequestContext(auth=auth)
    handle = await service.open_stream(ChatCompletionRequest(model="groq/gpt-oss-20b", stream=True, **HELLO), ctx)
    async for _ in handle.chunks:
        pass

    assert handle.usage.completion_tokens == 66  # not 4 + 20 + 66 = 90
    assert ctx.usage.completion_tokens == 66 and ctx.output_text == "xxx"  # what the trace will record


def test_all_providers_failing_before_first_chunk_gives_real_http_error(client, api_key, fake_providers):
    for fake in fake_providers.values():
        fake.fail_with = ProviderError(fake.name, "busy", status_code=429, retryable=True, kind="rate_limited")

    response = stream(client, api_key)

    assert response.status_code == 502
    assert response.json()["error"]["type"] == "upstream_error"


def test_provider_failing_mid_stream_sends_error_event(client, api_key, fake_providers):
    fake_providers["groq"].fail_mid_stream = ProviderError("groq", "dropped", status_code=None, retryable=True, kind="network")

    response = stream(client, api_key)

    assert response.status_code == 200  # already started, so the status can't change
    events = read_sse(response)
    assert "error" in events[-2]
    assert events[-1] == "[DONE]"
