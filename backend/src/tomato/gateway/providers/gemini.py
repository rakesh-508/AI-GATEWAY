"""Gemini adapter, using Google's OpenAI-compatible endpoint.

Gemini is *almost* OpenAI-compatible. The two quirks this adapter fixes:
1. Gemini sends errors as a LIST:   [{"error": {"message": "..."}}]
   instead of OpenAI's single object: {"error": {"message": "..."}}
2. Gemini signs its own tool calls ("thought signature") and answers 400 if an earlier tool call has none.
   So a chat that STARTED on Groq could never fall back to Gemini. Tool calls made by another model get
   Google's documented placeholder; a real signature is never touched.

Only those steps are overridden. Everything else comes from the shared parent.
"""

import httpx

from tomato.gateway.providers.openai_compatible import OpenAICompatibleProvider

GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai"
FOREIGN_TOOL_CALL = {"google": {"thought_signature": "skip_thought_signature_validator"}}


class GeminiProvider(OpenAICompatibleProvider):
    def __init__(self, api_key: str, base_url: str = GEMINI_BASE_URL, **kwargs):
        super().__init__(name="gemini", base_url=base_url, api_key=api_key, **kwargs)

    def _prepare_payload(self, payload: dict, model: str) -> dict:
        body = super()._prepare_payload(payload, model)
        body["messages"] = [_signed(message) for message in body.get("messages") or []]
        return body

    def _error_message(self, response: httpx.Response) -> str:
        try:
            data = response.json()
            if isinstance(data, list) and data:  # Gemini's list-shaped error
                data = data[0]
            return data["error"]["message"]
        except (ValueError, KeyError, TypeError, IndexError):
            return response.text[:300] or f"HTTP {response.status_code}"


def _signed(message: dict) -> dict:
    """The message, with the placeholder on tool calls that have no signature. Returns a COPY when it changes
    something: the same payload may go to another provider next."""
    calls = message.get("tool_calls")
    # Gemini signs only the FIRST of several parallel calls, so one signature means "Gemini made this message".
    if not calls or any(((c.get("extra_content") or {}).get("google") or {}).get("thought_signature") for c in calls):
        return message
    return {**message, "tool_calls": [{**calls[0], "extra_content": FOREIGN_TOOL_CALL}, *calls[1:]]}
