"""The router: turns "what the app asked for" into an ordered list of models to try.

    app asks for a model we know ("groq/gpt-oss-20b") → that model first, then the others as fallbacks
    app asks for "auto" or a name we don't know      → all models, ranked by the TEAM's policy
    app asks for "auto:fastest" (or another policy)  → ranked by that policy for this request only

Brief rules this covers:
- "per-route policy (cheapest, fastest, best quality)": the team's default, or auto:<policy> per request.
- "any model name your gateway does not know must route by the team's policy".

Only models whose provider is configured (has an API key) are ever returned.
"""

from dataclasses import dataclass

from tomato.gateway.catalog import ModelCatalog, ModelInfo
from tomato.gateway.providers.registry import ProviderRegistry
from tomato.gateway.routing.policies import DEFAULT_POLICY, RoutingPolicy
from tomato.shared.errors import UpstreamProviderError

AUTO_PREFIX = "auto:"


@dataclass(frozen=True)
class RoutePlan:
    policy: str                    # which policy ordered the list
    routed: bool                   # True if the gateway chose the model (auto or unknown name)
    candidates: list[ModelInfo]    # try in this order; Step 6 moves on to #2 if #1 fails


class Router:
    def __init__(self, catalog: ModelCatalog, registry: ProviderRegistry, policies: dict[str, RoutingPolicy]):
        self._catalog = catalog
        self.catalog = catalog
        self._registry = registry
        self._policies = policies

    def plan(self, requested_model: str, team_policy: str) -> RoutePlan:
        available = [m for m in self._catalog.all() if self._registry.get(m.provider) is not None]
        if not available:
            raise UpstreamProviderError("No LLM providers are configured on this gateway.")

        policy = self._choose_policy(requested_model, team_policy)
        ranked = policy.rank(available)

        requested = self._catalog.get(requested_model)
        if requested is not None and requested in available:
            # The app named a model: honour it, and keep the rest (in policy order) as fallbacks.
            others = [m for m in ranked if m != requested]
            return RoutePlan(policy=policy.name, routed=False, candidates=[requested, *others])

        return RoutePlan(policy=policy.name, routed=True, candidates=ranked)

    def _choose_policy(self, requested_model: str, team_policy: str) -> RoutingPolicy:
        if requested_model.startswith(AUTO_PREFIX):
            per_request = self._policies.get(requested_model[len(AUTO_PREFIX):])
            if per_request is not None:
                return per_request
        return self._policies.get(team_policy) or self._policies[DEFAULT_POLICY]
