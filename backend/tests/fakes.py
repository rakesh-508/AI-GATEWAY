"""A fake LLM provider for tests: no network, no cost, fully predictable.

This works because the gateway depends only on the LLMProvider interface (Liskov substitution:
the fake can stand in for Groq or Gemini, and the gateway can't tell the difference).
"""

from tomato.gateway.providers.base import ChatResult, LLMProvider, ProviderError, Usage


class FakeProvider(LLMProvider):
    def __init__(self, name: str, *, reply: str = "fake answer", fail_with: ProviderError | None = None):
        self.name = name
        self.reply = reply
        self.fail_with = fail_with            # fail before answering (like a 429 or 500)
        self.fail_mid_stream: ProviderError | None = None  # fail after the first chunk was sent
        self.calls: list[tuple[dict, str]] = []  # every (payload, model) it received, for checking
        self.replies: list[str] = []  # if set, chat() answers with these in order (then falls back to reply)

    async def chat(self, payload: dict, model: str) -> ChatResult:
        self.calls.append((payload, model))
        if self.fail_with:
            raise self.fail_with
        body = {
            "id": "chatcmpl-fake",
            "object": "chat.completion",
            "model": model,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": self.replies.pop(0) if self.replies else self.reply}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        }
        return ChatResult(provider=self.name, model=model, body=body, usage=Usage(10, 5), latency_ms=12.0)

    async def stream(self, payload: dict, model: str):
        """Streams the reply one word per chunk, then a usage-only chunk (like Groq does)."""
        self.calls.append((payload, model))
        if self.fail_with:
            raise self.fail_with
        for i, word in enumerate(self.reply.split(" ")):
            if i == 1 and self.fail_mid_stream:
                raise self.fail_mid_stream
            text = word if i == 0 else " " + word
            yield {"id": "chatcmpl-fake", "object": "chat.completion.chunk", "model": model,
                   "choices": [{"index": 0, "delta": {"content": text}, "finish_reason": None}]}
        yield {"id": "chatcmpl-fake", "object": "chat.completion.chunk", "model": model,
               "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}
        yield {"id": "chatcmpl-fake", "object": "chat.completion.chunk", "model": model, "choices": [],
               "usage": {"prompt_tokens": 10, "completion_tokens": 4, "total_tokens": 14}}
