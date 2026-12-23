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
        self.finish_reason = "stop"
        self.reply_fn = None  # optional (payload, model) -> str: the answer depends on the prompt (eval tests)
        self.message_fn = None  # optional (payload, model) -> full assistant message dict (tool-calling tests)
        self.replies: list[str] = []  # if set, chat() answers with these in order (then falls back to reply)

    async def chat(self, payload: dict, model: str) -> ChatResult:
        self.calls.append((payload, model))
        if self.fail_with:
            raise self.fail_with
        if self.message_fn:
            message = self.message_fn(payload, model)
        else:
            content = self.replies.pop(0) if self.replies else (self.reply_fn(payload, model) if self.reply_fn else self.reply)
            message = {"role": "assistant", "content": content}
        finish = "tool_calls" if message.get("tool_calls") else self.finish_reason
        body = {
            "id": "chatcmpl-fake",
            "object": "chat.completion",
            "model": model,
            "choices": [{"index": 0, "message": message, "finish_reason": finish}],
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


class FakeEmbedder:
    """Embeddings for tests: hand-made vectors, so every similarity score is known exactly.

    vectors maps a question to (angle in degrees from the base direction). cos(angle) = similarity
    with the base question: 0° → 1.0, 11.5° → 0.98, 23° → 0.92. Unknown texts get their own direction.
    """

    name = "fake-embedder"

    def __init__(self, angles: dict[str, float] | None = None):
        self.angles = angles or {}
        self.calls: list[str] = []
        self.fail = False
        self._unknown: dict[str, int] = {}

    async def embed(self, text: str) -> list[float]:
        import math
        self.calls.append(text)
        if self.fail:
            raise RuntimeError("embedder down")
        vector = [0.0] * 768
        if text in self.angles:
            a = math.radians(self.angles[text])
            vector[0], vector[1] = math.cos(a), math.sin(a)
        else:
            slot = self._unknown.setdefault(text, 2 + len(self._unknown))  # orthogonal: similarity 0
            vector[slot] = 1.0
        return vector
