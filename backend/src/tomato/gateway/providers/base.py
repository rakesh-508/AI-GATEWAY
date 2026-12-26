"""The provider interface: the one shape every LLM provider must fit.

Pattern: Adapter. Each provider (Groq, Gemini, ...) gets an adapter class that turns its own
API into this interface. The rest of the gateway only knows LLMProvider, never Groq or Gemini.

SOLID:
- L (Liskov): any LLMProvider can replace any other, and the gateway still works.
- O (open/closed): a new provider is a new class. Existing code doesn't change.
- D (dependency inversion): routing, fallbacks and the endpoint depend on this interface.
"""

from abc import ABC, abstractmethod
from collections.abc import AsyncIterator
from dataclasses import dataclass


@dataclass(frozen=True)
class Usage:
    """Token counts as reported by the provider. Used for cost (₹) and budgets in Step 7."""

    prompt_tokens: int = 0
    completion_tokens: int = 0  # ALL billed output tokens, including hidden "thinking" tokens

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens

    @classmethod
    def from_openai(cls, usage: dict | None) -> "Usage":
        """Read an OpenAI-format usage object, counting hidden thinking tokens as output.

        Providers report thinking ("reasoning") tokens differently:
            Groq:   completion_tokens already INCLUDES them (completion_tokens_details.reasoning_tokens is a part of it)
            Gemini: completion_tokens EXCLUDES them; they appear only in total_tokens
                    e.g. prompt 31 + completion 12, but total 288 → 245 thinking tokens
        Both bill thinking at the output price. So anything in total_tokens beyond prompt + completion
        is counted as output; otherwise budgets would undercharge Gemini, here by about 20×.
        """
        usage = usage or {}
        prompt = int(usage.get("prompt_tokens") or 0)
        completion = int(usage.get("completion_tokens") or 0)
        total = int(usage.get("total_tokens") or 0)
        hidden = max(0, total - prompt - completion)
        return cls(prompt_tokens=prompt, completion_tokens=completion + hidden)


@dataclass(frozen=True)
class ChatResult:
    """What every provider returns, whichever provider it is."""

    provider: str      # "groq", "gemini"
    model: str         # the provider's model id, e.g. "openai/gpt-oss-20b"
    body: dict         # the full response, in OpenAI format
    usage: Usage
    latency_ms: float  # time spent waiting for the provider
    failed_wait_ms: float = 0.0  # time lost before that on tries that failed (set by RetryingProvider)


class ProviderError(Exception):
    """Any failure talking to a provider, in one shape.

    retryable is the important part. Step 6 uses it to decide what to do next:
      True  → 429 (rate limited), 5xx (provider broken), timeout, network error: try again or fall back
      False → 400/401/404 (our request is wrong): retrying won't help, so fail fast
    """

    def __init__(self, provider: str, message: str, *, status_code: int | None, retryable: bool, kind: str):
        super().__init__(f"[{provider}] {message}")
        self.provider = provider
        self.message = message
        self.status_code = status_code
        self.retryable = retryable
        self.kind = kind  # "rate_limited", "server_error", "timeout", "network", "bad_request"


class LLMProvider(ABC):
    """The interface. Every provider adapter must implement chat()."""

    name: str

    @abstractmethod
    async def chat(self, payload: dict, model: str) -> ChatResult:
        """Send one chat request (OpenAI format) to this provider's `model` and return the result."""

    @abstractmethod
    def stream(self, payload: dict, model: str) -> AsyncIterator[dict]:
        """Send a streaming chat request. Yields each chunk (OpenAI chunk format) as it arrives.

        Must raise ProviderError for failures, like chat(). The last chunks include `usage`.
        """

    async def aclose(self) -> None:
        """Release network connections when the app shuts down."""
