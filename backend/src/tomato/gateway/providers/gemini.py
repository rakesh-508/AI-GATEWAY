"""Gemini adapter, using Google's OpenAI-compatible endpoint.

Gemini is *almost* OpenAI-compatible. The quirk this adapter fixes:
Gemini sends errors as a LIST:   [{"error": {"message": "..."}}]
instead of OpenAI's single object: {"error": {"message": "..."}}

Only that one step (_error_message) is overridden. Everything else comes from the shared parent.
"""

import httpx

from tomato.gateway.providers.openai_compatible import OpenAICompatibleProvider

GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai"


class GeminiProvider(OpenAICompatibleProvider):
    def __init__(self, api_key: str, base_url: str = GEMINI_BASE_URL, **kwargs):
        super().__init__(name="gemini", base_url=base_url, api_key=api_key, **kwargs)

    def _error_message(self, response: httpx.Response) -> str:
        try:
            data = response.json()
            if isinstance(data, list) and data:  # Gemini's list-shaped error
                data = data[0]
            return data["error"]["message"]
        except (ValueError, KeyError, TypeError, IndexError):
            return response.text[:300] or f"HTTP {response.status_code}"
