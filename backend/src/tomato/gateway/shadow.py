"""Shadow traffic (G3): "would the candidate model have answered as well?", tested on real requests, risk-free.

    team "support" runs a shadow test: candidate gemini/flash-lite, 20% of requests
    real request → production model answers → the user gets that answer, as always
                              └─ 20% of the time, AFTER answering: the same (already PII-redacted) payload
                                 goes to the candidate in the background; both answers are compared and
                                 saved in shadow_results. The user never sees the candidate's answer.

Analogy: a trainee chef cooks the same order next to the head chef. Only the head chef's plate goes out;
the manager tastes both and notes how often they match, how long each took, and what each cost.

Rules, so a shadow can never hurt production:
- After the real answer, as a background task. The user doesn't wait for it.
- A cap on copies in flight per process (`shadow_max_in_flight`). Full → skip this one (counted), never queue.
- ONE try, no retries, no fallback. The breaker is only READ: a closed breaker → go; open/half-open → skip.
  (allow_request() would take the half-open probe slot that real traffic needs.)
- Never charged to the team's budget, never counted in routing latency or the breaker, never cached.
  Its cost is recorded in shadow_results, so the report shows what switching WOULD cost.
- Not copied: streams, tool calls, cache hits, eval traffic (X-Tomato-Fallback: off), requests where the
  candidate is the model that already answered, chaos-failed providers.

Comparing two answers:
- exact_match      same text after trimming and lower-casing (classification answers: "APPROVE")
- text_similarity  wording overlap 0..1 (difflib); works without any embedder
- similarity       MEANING: cosine of the two answers' embeddings (Gemini), if an embedder is configured
"""

from __future__ import annotations

import asyncio
import difflib
import logging
import math
import random
import time
import uuid
from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING, Callable

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tomato.gateway.cache.embeddings import Embedder
from tomato.gateway.catalog import ModelCatalog, ModelInfo
from tomato.gateway.guardrails.schema import answer_text
from tomato.gateway.providers.base import ProviderError
from tomato.gateway.providers.registry import ProviderRegistry
from tomato.gateway.resilience.circuit_breaker import BreakerRegistry, BreakerState
from tomato.gateway.shadow_config import ShadowConfig
from tomato.shared.models import ShadowResult
from tomato.traces.model import safe_preview

if TYPE_CHECKING:  # type hints only: context.py imports auth.py, which imports this module
    from tomato.gateway.context import RequestContext

log = logging.getLogger(__name__)
COMPARE_CHARS = 4000  # difflib is O(n²) in the worst case: compare the start of long answers only


# ------------------------------------------------------------------------------------------ comparing

def _normal(text: str) -> str:
    return " ".join(text.lower().split())


def exact_match(a: str, b: str) -> bool:
    return _normal(a) == _normal(b)


def text_similarity(a: str, b: str) -> float:
    a, b = _normal(a)[:COMPARE_CHARS], _normal(b)[:COMPARE_CHARS]
    if not a and not b:
        return 1.0
    return round(difflib.SequenceMatcher(None, a.split(), b.split(), autojunk=False).ratio(), 4)


def cosine(u: list[float], v: list[float]) -> float:
    dot = sum(x * y for x, y in zip(u, v))
    norm = math.sqrt(sum(x * x for x in u)) * math.sqrt(sum(y * y for y in v))
    return round(dot / norm, 4) if norm else 0.0


# ------------------------------------------------------------------------------------------ the runner

@dataclass(frozen=True)
class _Primary:
    """What production did, copied out of the request context before the request finishes."""
    request_id: uuid.UUID
    team_id: uuid.UUID
    model: str
    answer: str
    latency_ms: float | None
    cost_inr: Decimal
    tokens: int


class ShadowRunner:
    def __init__(self, registry: ProviderRegistry, catalog: ModelCatalog, breakers: BreakerRegistry,
                 sessionmaker: async_sessionmaker[AsyncSession], embedder: Embedder | None = None,
                 *, max_in_flight: int = 4, rng: Callable[[], float] = random.random):
        self._registry = registry
        self._catalog = catalog
        self._breakers = breakers
        self._sessions = sessionmaker
        self._embedder = embedder
        self._max_in_flight = max_in_flight
        self._rng = rng
        self._tasks: set[asyncio.Task] = set()
        self.stats = {"started": 0, "dropped_busy": 0, "skipped_breaker": 0}

    def maybe_shadow(self, ctx: RequestContext, payload: dict, answered_by: ModelInfo) -> bool:
        """Called after a successful, non-cached, non-stream answer. Returns True if a copy was started."""
        config = ctx.auth.shadow
        if config is None or ctx.no_fallback or payload.get("tools"):
            return False
        candidate = self._catalog.get(config.candidate_model)
        if candidate is None or candidate.name == answered_by.name or candidate.provider in ctx.failing:
            return False
        if self._rng() * 100 >= config.sample_percent:
            return False  # not in the sample
        if self._breakers.get(candidate.provider).state is not BreakerState.CLOSED:
            self.stats["skipped_breaker"] += 1
            return False
        if len(self._tasks) >= self._max_in_flight:
            self.stats["dropped_busy"] += 1  # never queue: a backlog would grow without bound under load
            return False
        primary = _Primary(uuid.UUID(ctx.request_id), ctx.auth.team_id, answered_by.name, ctx.output_text,
                           ctx.provider_ms, ctx.cost_inr, ctx.usage.total_tokens)
        task = asyncio.create_task(self._run(config, candidate, dict(payload), primary))
        self._tasks.add(task)  # keep a reference, or Python may garbage-collect the running task
        task.add_done_callback(self._tasks.discard)
        self.stats["started"] += 1
        return True

    async def _run(self, config: ShadowConfig, candidate: ModelInfo, payload: dict, primary: _Primary) -> None:
        row = ShadowResult(shadow_test_id=config.id, team_id=primary.team_id, request_id=primary.request_id,
                           primary_model=primary.model, candidate_model=candidate.name,
                           primary_latency_ms=primary.latency_ms, primary_cost_inr=primary.cost_inr,
                           primary_tokens=primary.tokens, primary_preview=safe_preview(primary.answer))
        try:
            provider = self._registry.get(candidate.provider)
            if provider is None:
                raise ProviderError(candidate.provider, "provider not configured", status_code=None,
                                    retryable=False, kind="not_configured")
            provider = getattr(provider, "inner", provider)  # one try: no RetryingProvider
            result = await provider.chat(payload, candidate.provider_model)
            answer = answer_text(result.body) or ""
            row.status = "ok"
            row.candidate_latency_ms = result.latency_ms
            row.candidate_cost_inr = candidate.cost_inr(result.usage)
            row.candidate_tokens = result.usage.total_tokens
            row.candidate_preview = safe_preview(answer)
            row.exact_match = exact_match(primary.answer, answer)
            row.text_similarity = text_similarity(primary.answer, answer)
            row.similarity = 1.0 if row.exact_match else await self._meaning(primary.answer, answer)
        except ProviderError as error:
            row.status, row.error_code = "error", error.kind
        except Exception as error:  # a shadow must never crash anything
            log.warning("shadow call failed: %s", error)
            row.status, row.error_code = "error", "internal"
        try:
            async with self._sessions() as session:
                session.add(row)
                await session.commit()
        except Exception as error:
            log.warning("could not save shadow result: %s", error)

    async def _meaning(self, a: str, b: str) -> float | None:
        if self._embedder is None or not a.strip() or not b.strip():
            return None
        try:
            u, v = await asyncio.gather(self._embedder.embed(a[:COMPARE_CHARS]), self._embedder.embed(b[:COMPARE_CHARS]))
            return cosine(u, v)
        except Exception as error:
            log.info("shadow: no embedding, wording similarity only: %s", error)
            return None

    async def drain(self) -> None:
        """Wait for copies in flight (shutdown, and tests)."""
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)
