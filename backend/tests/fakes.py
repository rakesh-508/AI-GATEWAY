"""A fake LLM provider for tests: no network, no cost, fully predictable.

This works because the gateway depends only on the LLMProvider interface (Liskov substitution:
the fake can stand in for Groq or Gemini, and the gateway can't tell the difference).
"""

from tomato.gateway.providers.base import ChatResult, LLMProvider, ProviderError, Usage


class FakeProvider(LLMProvider):
    def __init__(self, name: str, *, reply: str = "fake answer", fail_with: ProviderError | None = None):
        self.name = name
        self.reply = reply
        self.fail_with = fail_with
        self.calls: list[tuple[dict, str]] = []  # every (payload, model) it received, for checking

    async def chat(self, payload: dict, model: str) -> ChatResult:
        self.calls.append((payload, model))
        if self.fail_with:
            raise self.fail_with
        body = {
            "id": "chatcmpl-fake",
            "object": "chat.completion",
            "model": model,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": self.reply}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        }
        return ChatResult(provider=self.name, model=model, body=body, usage=Usage(10, 5), latency_ms=12.0)
