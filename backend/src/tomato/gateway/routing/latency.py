"""Measured speed of each model, so the "fastest" policy uses real numbers, not guesses.

We keep an exponentially weighted moving average (EWMA) per model:
    new_average = 0.8 × old_average + 0.2 × latest_measurement
Recent requests count more, so if a provider slows down, "fastest" notices within a few requests.
One bad request doesn't swing the number wildly.

Kept in memory, per gateway process. Fast (no database on the hot path), and it's fine to
lose on restart: it relearns from the next few requests.
"""

from tomato.gateway.catalog import ModelInfo

SMOOTHING = 0.2  # weight of the newest measurement


class LatencyTracker:
    def __init__(self) -> None:
        self._average_ms: dict[str, float] = {}

    def record(self, model_name: str, latency_ms: float) -> None:
        previous = self._average_ms.get(model_name)
        if previous is None:
            self._average_ms[model_name] = latency_ms
        else:
            self._average_ms[model_name] = (1 - SMOOTHING) * previous + SMOOTHING * latency_ms

    def estimate_ms(self, model: ModelInfo) -> float:
        """Measured average if we have one, otherwise the catalog's rough guess."""
        return self._average_ms.get(model.name, float(model.typical_latency_ms))

    def snapshot(self) -> dict[str, float]:
        return dict(self._average_ms)
