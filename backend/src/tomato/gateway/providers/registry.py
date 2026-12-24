"""The provider registry: the "phone book" from provider name to adapter.

    "groq"   → GroqProvider
    "gemini" → GeminiProvider

Pattern: Registry, plus a small Factory (build_registry) that creates the adapters at startup.
Adding a provider = one more line in build_registry(). Nothing that *uses* the registry changes (O in SOLID).
"""

from tomato.gateway.providers.base import LLMProvider
from tomato.gateway.providers.gemini import GeminiProvider
from tomato.gateway.providers.groq import GroqProvider
from tomato.shared.config import Settings


class ProviderRegistry:
    def __init__(self, providers: list[LLMProvider]):
        self._providers = {provider.name: provider for provider in providers}

    def get(self, name: str) -> LLMProvider | None:
        return self._providers.get(name)

    def names(self) -> list[str]:
        return list(self._providers)

    def all(self) -> list[LLMProvider]:
        return list(self._providers.values())

    async def aclose(self) -> None:
        for provider in self._providers.values():
            await provider.aclose()


def build_registry(settings: Settings) -> ProviderRegistry:
    """Create one adapter per provider that has a key configured. Called once, at startup."""
    providers: list[LLMProvider] = []
    if settings.groq_api_key:
        providers.append(GroqProvider(api_key=settings.groq_api_key, base_url=settings.groq_base_url,
                                      timeout_s=settings.provider_timeout_s))
    if settings.gemini_api_key:
        providers.append(GeminiProvider(api_key=settings.gemini_api_key, base_url=settings.gemini_base_url,
                                        timeout_s=settings.provider_timeout_s))
    return ProviderRegistry(providers)
