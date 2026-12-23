"""The request shape of POST /v1/chat/completions (OpenAI format).

We check only what the gateway itself needs (model, messages, stream).
extra="allow" keeps every other OpenAI field (tools, temperature, response_format, ...)
and passes it through to the provider unchanged. So new OpenAI features keep working
without us listing them all.
"""

from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class ChatCompletionRequest(BaseModel):
    model_config = ConfigDict(extra="allow")

    model: str
    messages: list[dict[str, Any]] = Field(min_length=1)
    stream: bool = False

    def wants_stream_usage(self) -> bool:
        """Did the app ask for the usage chunk at the end of a stream? (stream_options.include_usage)"""
        options = getattr(self, "stream_options", None) or {}
        return bool(options.get("include_usage"))

    def provider_payload(self) -> dict[str, Any]:
        """Everything except `model`: the adapter sets the provider's own model name."""
        return self.model_dump(exclude={"model"}, exclude_none=True)
