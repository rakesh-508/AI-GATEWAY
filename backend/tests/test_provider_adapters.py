"""Tests for the REAL adapters, with a fake network (httpx.MockTransport) instead of Groq/Gemini.

The adapter code runs for real (building the request, parsing SSE, reading errors), but no
request leaves the machine and no tokens are spent.
"""

import json

import httpx
import pytest

from tomato.gateway.providers.base import ProviderError
from tomato.gateway.providers.gemini import GeminiProvider
from tomato.gateway.providers.groq import GroqProvider


def provider_with(cls, handler):
    """Build an adapter whose HTTP client talks to `handler` instead of the internet."""
    client = httpx.AsyncClient(base_url="https://fake.test", transport=httpx.MockTransport(handler))
    return cls(api_key="test-key", http_client=client)


SSE_BODY = (
    'data: {"choices":[{"index":0,"delta":{"content":"Hel"}}]}\n\n'
    'data: {"choices":[{"index":0,"delta":{"content":"lo"}}]}\n\n'
    ": keep-alive comment\n\n"
    'data: {"choices":[],"usage":{"prompt_tokens":3,"completion_tokens":2}}\n\n'
    "data: [DONE]\n\n"
)


async def test_stream_parses_sse_and_always_requests_usage():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, text=SSE_BODY, headers={"content-type": "text/event-stream"})

    provider = provider_with(GroqProvider, handler)
    chunks = [chunk async for chunk in provider.stream({"messages": []}, "m")]

    assert seen["body"]["stream"] is True
    assert seen["body"]["stream_options"]["include_usage"] is True  # Gemini needs this to report usage
    assert seen["body"]["model"] == "m"
    assert len(chunks) == 3  # comment line skipped, [DONE] not yielded
    assert chunks[-1]["usage"]["completion_tokens"] == 2


async def test_stream_error_before_first_chunk_raises_provider_error():
    provider = provider_with(GroqProvider, lambda r: httpx.Response(429, json={"error": {"message": "slow down"}}))

    with pytest.raises(ProviderError) as caught:
        async for _ in provider.stream({"messages": []}, "m"):
            pass

    assert caught.value.kind == "rate_limited"
    assert caught.value.retryable is True
    assert caught.value.message == "slow down"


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
