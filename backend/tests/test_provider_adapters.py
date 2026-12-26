"""Tests for the REAL adapters, with a fake network instead of Groq/Gemini.

The adapter code runs for real (building the request, parsing SSE, reading errors), but no
request leaves the machine and no tokens are spent.
- chat() uses httpx → faked with httpx.MockTransport.
- stream() uses aiohttp (less CPU per chunk, G2) → a tiny real HTTP server on 127.0.0.1 (aiohttp's TestServer).
"""

import asyncio
import json
from contextlib import asynccontextmanager

import httpx
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from tomato.gateway.providers.base import ProviderError
from tomato.gateway.providers.gemini import GeminiProvider
from tomato.gateway.providers.groq import GroqProvider


def provider_with(cls, handler):
    """Build an adapter whose HTTP client talks to `handler` instead of the internet."""
    client = httpx.AsyncClient(base_url="https://fake.test", transport=httpx.MockTransport(handler))
    return cls(api_key="test-key", http_client=client)


@asynccontextmanager
async def streaming_provider(cls, handler, **kwargs):
    """An adapter whose stream() talks to a local server running `handler` (an aiohttp request handler)."""
    app = web.Application()
    app.router.add_post("/v1/chat/completions", handler)
    server = TestServer(app)
    await server.start_server()
    provider = cls(api_key="test-key", base_url=str(server.make_url("/v1")), **kwargs)
    try:
        yield provider
    finally:
        await provider.aclose()
        await server.close()


SSE_BODY = (
    'data: {"choices":[{"index":0,"delta":{"content":"Hel"}}]}\n\n'
    'data: {"choices":[{"index":0,"delta":{"content":"lo"}}]}\n\n'
    ": keep-alive comment\n\n"
    'data: {"choices":[],"usage":{"prompt_tokens":3,"completion_tokens":2}}\n\n'
    "data: [DONE]\n\n"
)


async def test_stream_parses_sse_and_always_requests_usage():
    seen = {}

    async def handler(request: web.Request) -> web.Response:
        seen["body"], seen["auth"] = await request.json(), request.headers.get("Authorization")
        return web.Response(text=SSE_BODY, content_type="text/event-stream")

    async with streaming_provider(GroqProvider, handler) as provider:
        chunks = [chunk async for chunk in provider.stream({"messages": []}, "m")]

    assert seen["auth"] == "Bearer test-key"
    assert seen["body"]["stream"] is True
    assert seen["body"]["stream_options"]["include_usage"] is True  # Gemini needs this to report usage
    assert seen["body"]["model"] == "m"
    assert len(chunks) == 3  # comment line skipped, [DONE] not yielded
    assert chunks[-1]["usage"]["completion_tokens"] == 2


async def test_stream_error_before_first_chunk_raises_provider_error():
    async def handler(request):
        return web.json_response({"error": {"message": "slow down"}}, status=429)

    async with streaming_provider(GroqProvider, handler) as provider:
        with pytest.raises(ProviderError) as caught:
            async for _ in provider.stream({"messages": []}, "m"):
                pass

    assert caught.value.kind == "rate_limited"
    assert caught.value.retryable is True
    assert caught.value.message == "slow down"


async def test_stream_gemini_error_uses_the_gemini_message_parser():
    async def handler(request):
        return web.json_response([{"error": {"message": "no such model"}}], status=404)

    async with streaming_provider(GeminiProvider, handler) as provider:
        with pytest.raises(ProviderError) as caught:
            async for _ in provider.stream({"messages": []}, "m"):
                pass

    assert caught.value.message == "no such model" and caught.value.retryable is False


async def test_stream_silence_longer_than_the_timeout_is_a_retryable_timeout():
    async def handler(request):
        response = web.StreamResponse(headers={"content-type": "text/event-stream"})
        await response.prepare(request)
        await response.write(b'data: {"choices":[{"index":0,"delta":{"content":"Hi"}}]}\n\n')
        await asyncio.sleep(2)  # then nothing: the provider has hung
        return response

    async with streaming_provider(GroqProvider, handler, timeout_s=0.3) as provider:
        got = []
        with pytest.raises(ProviderError) as caught:
            async for chunk in provider.stream({"messages": []}, "m"):
                got.append(chunk)

    assert len(got) == 1  # the first piece arrived, then the silence was cut off
    assert caught.value.kind == "timeout" and caught.value.retryable is True


async def test_stream_to_a_dead_address_is_a_retryable_network_error():
    provider = GroqProvider(api_key="k", base_url="http://127.0.0.1:9")  # nothing listens on port 9
    try:
        with pytest.raises(ProviderError) as caught:
            async for _ in provider.stream({"messages": []}, "m"):
                pass
    finally:
        await provider.aclose()

    assert caught.value.kind == "network" and caught.value.retryable is True


async def test_gemini_list_shaped_error_is_unwrapped():
    provider = provider_with(GeminiProvider, lambda r: httpx.Response(404, json=[{"error": {"message": "no such model"}}]))

    with pytest.raises(ProviderError) as caught:
        await provider.chat({"messages": []}, "m")

    assert caught.value.message == "no such model"
    assert caught.value.retryable is False


async def test_server_errors_are_retryable_and_bad_requests_are_not():
    for status, retryable in [(500, True), (503, True), (429, True), (400, False), (401, False)]:
        provider = provider_with(GroqProvider, lambda r, s=status: httpx.Response(s, json={"error": {"message": "x"}}))
        with pytest.raises(ProviderError) as caught:
            await provider.chat({"messages": []}, "m")
        assert caught.value.retryable is retryable, status


async def test_timeout_is_retryable():
    def handler(request):
        raise httpx.ReadTimeout("too slow", request=request)

    provider = provider_with(GroqProvider, handler)
    with pytest.raises(ProviderError) as caught:
        await provider.chat({"messages": []}, "m")

    assert caught.value.kind == "timeout"
    assert caught.value.retryable is True


def _tool_call(call_id, signature=None):
    call = {"id": call_id, "type": "function", "function": {"name": "get_order", "arguments": "{}"}}
    return call | ({"extra_content": {"google": {"thought_signature": signature}}} if signature else {})


async def _sent_to_gemini(messages):
    seen = {}

    def handler(request):
        seen.update(json.loads(request.content))
        return httpx.Response(200, json={"choices": []})
    await provider_with(GeminiProvider, handler).chat({"messages": messages}, "m")
    return seen["messages"]


async def test_gemini_accepts_a_tool_chat_started_by_another_model():
    """Seen live: Groq hit its limit in the middle of a refund chat, and Gemini answered 400 (no thought signature)."""
    messages = [{"role": "user", "content": "refund"},
                {"role": "assistant", "content": None, "tool_calls": [_tool_call("a"), _tool_call("b")]},
                {"role": "tool", "tool_call_id": "a", "content": "{}"}]
    before = json.dumps(messages)

    sent = await _sent_to_gemini(messages)

    assert sent[1]["tool_calls"] == [_tool_call("a", "skip_thought_signature_validator"), _tool_call("b")]
    assert (sent[0], sent[2]) == (messages[0], messages[2])
    assert json.dumps(messages) == before  # the same payload may go to another provider next


async def test_a_real_gemini_signature_is_never_changed():
    messages = [{"role": "assistant", "content": None, "tool_calls": [_tool_call("a", "real"), _tool_call("b")]}]
    assert await _sent_to_gemini(messages) == messages


def test_usage_counts_gemini_hidden_thinking_tokens_as_output():
    from tomato.gateway.providers.base import Usage

    gemini = Usage.from_openai({"prompt_tokens": 31, "completion_tokens": 12, "total_tokens": 288})
    groq = Usage.from_openai({"prompt_tokens": 98, "completion_tokens": 133, "total_tokens": 231,
                              "completion_tokens_details": {"reasoning_tokens": 116}})

    assert (gemini.prompt_tokens, gemini.completion_tokens) == (31, 257)  # 12 visible + 245 thinking
    assert (groq.prompt_tokens, groq.completion_tokens) == (98, 133)      # thinking already inside 133
    assert Usage.from_openai(None) == Usage(0, 0)
    assert Usage.from_openai({"prompt_tokens": 5, "completion_tokens": 2}) == Usage(5, 2)  # no total given


async def test_chat_result_usage_includes_gemini_thinking():
    body = {"choices": [{"index": 0, "message": {"role": "assistant", "content": "3h 25m"}}],
            "usage": {"prompt_tokens": 31, "completion_tokens": 12, "total_tokens": 288}}
    provider = provider_with(GeminiProvider, lambda r: httpx.Response(200, json=body))

    result = await provider.chat({"messages": []}, "m")

    assert result.usage.completion_tokens == 257
