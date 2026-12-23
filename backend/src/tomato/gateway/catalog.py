"""The model catalog: the "menu" of models the gateway offers.

For each model it records which provider serves it, its real name there, its price in ₹,
and rough quality and speed scores.
- Step 5 (routing) uses quality, speed and price to pick a model for model="auto".
- Step 7 (budgets) uses price to turn token counts into ₹.

Prices are APPROXIMATE list prices in USD per 1 million tokens, converted at USD_TO_INR.
TODO before submitting: check them against groq.com/pricing and ai.google.dev/pricing.
We use free tiers while developing, but we still track what the traffic *would* cost.
"""

from dataclasses import dataclass
from decimal import Decimal

from tomato.gateway.providers.base import Usage

USD_TO_INR = Decimal("88")
ONE_MILLION = Decimal(1_000_000)


@dataclass(frozen=True)
class ModelInfo:
    name: str                 # the name apps send, e.g. "groq/gpt-oss-20b"
    provider: str             # which adapter serves it: "groq" or "gemini"
    provider_model: str       # the model's real name at the provider
    input_usd_per_1m: Decimal
    output_usd_per_1m: Decimal
    quality: int              # 1–10, our rough score, used by the "best quality" policy
    typical_latency_ms: int   # rough speed, used by the "fastest" policy until we measure real speed

    def cost_inr(self, usage: Usage) -> Decimal:
        """₹ cost of one request: tokens × price per token, converted to rupees."""
        usd = (
            Decimal(usage.prompt_tokens) * self.input_usd_per_1m
            + Decimal(usage.completion_tokens) * self.output_usd_per_1m
        ) / ONE_MILLION
        return (usd * USD_TO_INR).quantize(Decimal("0.000001"))


DEFAULT_MODELS = [
    ModelInfo("groq/gpt-oss-20b", "groq", "openai/gpt-oss-20b",
              Decimal("0.075"), Decimal("0.30"), quality=6, typical_latency_ms=600),
    ModelInfo("groq/gpt-oss-120b", "groq", "openai/gpt-oss-120b",
              Decimal("0.15"), Decimal("0.60"), quality=8, typical_latency_ms=800),
    ModelInfo("gemini/flash-lite", "gemini", "gemini-flash-lite-latest",
              Decimal("0.10"), Decimal("0.40"), quality=6, typical_latency_ms=1500),
    ModelInfo("gemini/flash", "gemini", "gemini-3.5-flash",
              Decimal("0.30"), Decimal("2.50"), quality=9, typical_latency_ms=8000),
]


class ModelCatalog:
    """Look up models by name. Read-only after creation."""

    def __init__(self, models: list[ModelInfo]):
        self._by_name = {model.name: model for model in models}

    def get(self, name: str) -> ModelInfo | None:
        """None means "not on our menu". The endpoint then routes by the team's policy (brief rule)."""
        return self._by_name.get(name)

    def all(self) -> list[ModelInfo]:
        return list(self._by_name.values())

    def for_provider(self, provider: str) -> list[ModelInfo]:
        return [model for model in self._by_name.values() if model.provider == provider]
