"""Routing policies. Each one ranks models in its own order of preference.

Pattern: Strategy. Every policy has the same method, rank(models) → ordered list.
The router asks "policy, rank these" and doesn't care which policy it is.

The ranked list is also the fallback order for Step 6: if #1 fails, try #2.

SOLID: O (a new policy is a new class plus one line in POLICIES), S (each class knows one way of choosing).
"""

from typing import Protocol

from tomato.gateway.catalog import ModelInfo
from tomato.gateway.routing.latency import LatencyTracker


class RoutingPolicy(Protocol):
    name: str

    def rank(self, models: list[ModelInfo]) -> list[ModelInfo]: ...


def blended_price(model: ModelInfo) -> float:
    """One price number to compare models. Typical chat requests have about 3× more input than
    output tokens, so input counts 3 and output counts 1."""
    return float(3 * model.input_usd_per_1m + model.output_usd_per_1m) / 4


class CheapestPolicy:
    name = "cheapest"

    def rank(self, models: list[ModelInfo]) -> list[ModelInfo]:
        return sorted(models, key=lambda m: (blended_price(m), -m.quality))


class BestQualityPolicy:
    name = "best_quality"

    def rank(self, models: list[ModelInfo]) -> list[ModelInfo]:
        # highest quality first; if two are equal, the cheaper one first
        return sorted(models, key=lambda m: (-m.quality, blended_price(m)))


class FastestPolicy:
    name = "fastest"

    def __init__(self, latency: LatencyTracker):
        self._latency = latency  # measured speeds, shared with the rest of the gateway

    def rank(self, models: list[ModelInfo]) -> list[ModelInfo]:
        return sorted(models, key=lambda m: (self._latency.estimate_ms(m), blended_price(m)))


DEFAULT_POLICY = "cheapest"
POLICY_NAMES = ("cheapest", "fastest", "best_quality")  # what the admin UI may pick; a test keeps it in sync


def build_policies(latency: LatencyTracker) -> dict[str, RoutingPolicy]:
    """All policies by name. Adding one = one more entry here."""
    policies: list[RoutingPolicy] = [CheapestPolicy(), FastestPolicy(latency), BestQualityPolicy()]
    return {policy.name: policy for policy in policies}
