"""Groq adapter. Groq follows the OpenAI format closely, so it only sets its name and address."""

from tomato.gateway.providers.openai_compatible import OpenAICompatibleProvider

GROQ_BASE_URL = "https://api.groq.com/openai/v1"


class GroqProvider(OpenAICompatibleProvider):
    def __init__(self, api_key: str, base_url: str = GROQ_BASE_URL, **kwargs):
        super().__init__(name="groq", base_url=base_url, api_key=api_key, **kwargs)
