"""The request shape of POST /v1/chat/completions (OpenAI format).

We check only what the gateway itself needs (model, messages, stream).
extra="allow" keeps every other OpenAI field (tools, temperature, response_format, ...)
and passes it through to the provider unchanged. So new OpenAI features keep working
without us listing them all.
"""

from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator


class ChatCompletionRequest(BaseModel):
    model_config = ConfigDict(extra="allow")

    model: str
    messages: list[dict[str, Any]] = Field(default_factory=list)
    stream: bool = False
    prompt: dict[str, Any] | None = None  # a registry prompt (Step 11), OpenAI's {"id", "version", "variables"}

    @model_validator(mode="after")
    def _needs_messages_or_prompt(self) -> "ChatCompletionRequest":
        if not self.messages and not self.prompt:
            raise ValueError("Send 'messages', or a registry 'prompt', or both.")
        return self

    def wants_stream_usage(self) -> bool:
        """Did the app ask for the usage chunk at the end of a stream? (stream_options.include_usage)"""
        options = getattr(self, "stream_options", None) or {}
        return bool(options.get("include_usage"))

    def provider_payload(self) -> dict[str, Any]:
        """Everything except `model`: the adapter sets the provider's own model name."""
        return self.model_dump(exclude={"model", "prompt"}, exclude_none=True)  # prompt is ours, not the provider's
