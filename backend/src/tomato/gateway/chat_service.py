"""ChatService: the steps of one chat request, separate from HTTP.

    1. find the model on the menu (catalog)
    2. find its provider's adapter (registry)
    3. call the adapter

Later steps add their work here, in order: routing (5), fallbacks (6), budgets (7),
guardrails (8), traces (9), cache (10). The endpoint stays small and only does HTTP.

SOLID: S (this class runs the request flow; the endpoint handles HTTP; adapters talk to providers),
       D (it receives the catalog and registry from outside, so tests can pass fakes).
"""

from dataclasses import dataclass

from tomato.gateway.auth import AuthContext
from tomato.gateway.catalog import ModelCatalog, ModelInfo
from tomato.gateway.providers.base import ChatResult, ProviderError
from tomato.gateway.providers.registry import ProviderRegistry
from tomato.gateway.schemas import ChatCompletionRequest
from tomato.shared.errors import InvalidRequestError, UpstreamProviderError

# Until Step 5 adds routing policies, unknown model names (including "auto") use this one.
FALLBACK_MODEL_NAME = "groq/gpt-oss-20b"


@dataclass(frozen=True)
class ChatOutcome:
    model: ModelInfo
    result: ChatResult


class ChatService:
    def __init__(self, catalog: ModelCatalog, registry: ProviderRegistry):
        self._catalog = catalog
        self._registry = registry

    async def complete(self, request: ChatCompletionRequest, auth: AuthContext) -> ChatOutcome:
        model = self._resolve_model(request.model)

        provider = self._registry.get(model.provider)
        if provider is None:
            raise UpstreamProviderError(f"Provider '{model.provider}' is not configured on this gateway.")

        try:
            result = await provider.chat(request.provider_payload(), model.provider_model)
        except ProviderError as error:
            if not error.retryable:
                # Our request was wrong (400/404). Tell the caller, with the provider's reason.
                raise InvalidRequestError(f"{error.provider} rejected the request: {error.message}") from error
            raise UpstreamProviderError(f"{error.provider} failed ({error.kind}): {error.message}") from error

        return ChatOutcome(model=model, result=result)

    def _resolve_model(self, name: str) -> ModelInfo:
        model = self._catalog.get(name)
        if model is None:
            # Brief: an unknown model name routes by the team's policy. Step 5 replaces this line.
            model = self._catalog.get(FALLBACK_MODEL_NAME)
        return model
