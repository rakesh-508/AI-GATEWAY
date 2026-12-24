"""EvalRunner: executes a queued run in the background, calling the REAL gateway for every answer.

    claim the oldest queued run  (UPDATE … FOR UPDATE SKIP LOCKED: two workers never take the same run)
      → for every prompt version × model × case, at most `concurrency` calls at once:
          POST {gateway}/v1/chat/completions  {"model": M, "prompt": {"id": P, "version": V, "variables": case}}
          headers X-Tomato-Cache: off     (the model's real answer, latency and cost — not a cached one)
                  X-Tomato-Fallback: off  (ONLY the model under test; if it's busy we wait, not switch)
          429 / 5xx / timeout → wait 5 s, 10 s, 20 s (+ jitter) and retry the SAME model, up to 4 tries
          → score the answer, keep latency, ₹, tokens, request id (= its trace)
      → summary per (version, model): accuracy, p50/p95 latency, cost → a recommended winner
      → revoke the run's temporary API key

Why through the gateway, not straight to Groq/Gemini: evals then measure exactly what production
does (same routing, guardrails, accounting), their spend counts against the team's budget, and each
eval call has a trace like any other request.

Found in the first live run (23 Dec 2026): 20 calls in 4 s hit Groq's and Gemini's free-tier limits (429);
the gateway correctly fell back to gpt-oss-120b, which would have mixed models in the comparison.
Hence no-fallback + wait-and-retry. If an answer still comes from another model, it's marked as an error:
a comparison of "model A" must only contain model A's answers.
"""

import asyncio
import logging
import random
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Protocol

import httpx
from redis.asyncio import Redis
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tomato.shared.auth_version import bump as bump_auth_version
from tomato.evals.scoring import score
from tomato.shared.models import ApiKey, EvalCase, EvalDataset, EvalResult, EvalRun, Prompt

log = logging.getLogger("tomato.evals")


def run_key_name(run_id: uuid.UUID | str) -> str:
    return f"eval:key:{run_id}"


@dataclass
class CallResult:
    status: int
    output: str | None = None
    model: str | None = None        # the model that REALLY answered (X-Tomato-Model)
    latency_ms: float = 0.0
    cost_inr: Decimal = Decimal(0)
    total_tokens: int = 0
    request_id: str | None = None
    error: str | None = None


class GatewayCaller(Protocol):
    async def chat(self, api_key: str, body: dict[str, Any]) -> CallResult: ...


def parse_response(status: int, headers: Any, body: Any, latency_ms: float) -> CallResult:
    result = CallResult(status=status, latency_ms=latency_ms, request_id=headers.get("x-request-id"),
                        model=headers.get("x-tomato-model"))
    if status != 200:
        error = body.get("error", {}) if isinstance(body, dict) else {}
        result.error = f"{status} {error.get('code', '')}: {error.get('message', '')}"[:500]
        return result
    result.output = body["choices"][0]["message"].get("content") or ""
    result.cost_inr = Decimal(headers.get("x-tomato-cost-inr") or "0")
    result.total_tokens = int((body.get("usage") or {}).get("total_tokens") or 0)
    return result


class HttpGatewayCaller:
    def __init__(self, base_url: str, timeout_s: float = 120.0):
        self._client = httpx.AsyncClient(base_url=base_url, timeout=timeout_s)

    async def chat(self, api_key: str, body: dict[str, Any]) -> CallResult:
        t0 = time.perf_counter()
        try:
            response = await self._client.post("/v1/chat/completions", json=body, headers={
                "Authorization": f"Bearer {api_key}", "X-Tomato-Cache": "off", "X-Tomato-Fallback": "off"})
            payload = response.json()
        except (httpx.HTTPError, ValueError) as error:
            return CallResult(status=0, error=f"gateway unreachable: {error}")
        return parse_response(response.status_code, response.headers, payload, (time.perf_counter() - t0) * 1000)

    async def aclose(self) -> None:
        await self._client.aclose()


def percentile(values: list[float], p: float) -> float | None:
    """Nearest-rank percentile: p95 of 20 values = the 19th smallest."""
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, round(p / 100 * len(ordered) + 0.4999))
    return round(ordered[min(rank, len(ordered)) - 1], 1)


def summarize(results: list[EvalResult]) -> dict[str, Any]:
    """One row per (version, model), plus the recommended winner:
    highest accuracy → then lowest cost → then lowest p95 latency."""
    groups: dict[tuple[int, str], list[EvalResult]] = {}
    for r in results:
        groups.setdefault((r.version, r.model), []).append(r)
    rows = []
    for (version, model), items in sorted(groups.items()):
        ok = [r for r in items if r.error is None]
        latencies = [r.latency_ms for r in ok if r.latency_ms is not None]
        cost = sum((r.cost_inr for r in items), Decimal(0))
        rows.append({
            "version": version, "model": model, "cases": len(items),
            "passed": sum(r.passed for r in items), "errors": len(items) - len(ok),
            "accuracy": round(sum(r.passed for r in items) / len(items), 4),
            "p50_ms": percentile(latencies, 50), "p95_ms": percentile(latencies, 95),
            "total_cost_inr": float(cost), "cost_per_case_inr": float(cost / len(items)),
            "total_tokens": sum(r.total_tokens for r in items),
        })
    winner = min(rows, key=lambda r: (-r["accuracy"], r["total_cost_inr"], r["p95_ms"] or 1e9)) if rows else None
    return {"rows": rows, "winner": {"version": winner["version"], "model": winner["model"]} if winner else None}


_CLAIM = text("""
    UPDATE eval_runs SET status = 'running', started_at = now()
    WHERE id = (SELECT id FROM eval_runs WHERE status = 'queued' ORDER BY created_at
                FOR UPDATE SKIP LOCKED LIMIT 1)
    RETURNING id
""")
_REQUEUE_STALE = text("""
    UPDATE eval_runs SET status = 'queued', started_at = NULL
    WHERE status = 'running' AND started_at < now() - interval '30 minutes'
""")


RETRYABLE = {0, 429, 500, 502, 503, 504}  # 0 = gateway unreachable


class EvalRunner:
    def __init__(self, sessionmaker: async_sessionmaker[AsyncSession], redis: Redis, caller: GatewayCaller,
                 *, concurrency: int = 2, max_tries: int = 4, base_delay_s: float = 5.0, sleep=asyncio.sleep):
        self._sessions = sessionmaker
        self._redis = redis
        self._caller = caller
        self._concurrency = concurrency
        self._max_tries = max_tries
        self._base_delay_s = base_delay_s
        self._sleep = sleep  # injectable, so tests don't really wait

    async def _call_with_retry(self, api_key: str, body: dict[str, Any]) -> CallResult:
        for attempt in range(1, self._max_tries + 1):
            call = await self._caller.chat(api_key, body)
            if call.status not in RETRYABLE or attempt == self._max_tries:
                return call
            # Busy or failing: wait 5 s, 10 s, 20 s (+ up to 1 s jitter so parallel calls don't retry in lockstep).
            # 35 s in total is longer than the circuit breaker's 30 s cooldown, so the last try reaches the
            # provider again instead of bouncing off an open breaker.
            await self._sleep(self._base_delay_s * 2 ** (attempt - 1) + random.random())
        return call

    async def requeue_stale(self) -> None:
        """A worker that crashed mid-run leaves it 'running' forever: after 30 minutes, queue it again."""
        async with self._sessions() as session:
            await session.execute(_REQUEUE_STALE)
            await session.commit()

    async def run_once(self) -> uuid.UUID | None:
        """Claim and execute the oldest queued run. Returns its id, or None if nothing is queued."""
        async with self._sessions() as session:
            run_id = (await session.execute(_CLAIM)).scalar()
            await session.commit()
        if run_id is None:
            return None
        try:
            await self._execute(run_id)
        except Exception as error:
            log.exception("eval run %s failed", run_id)
            await self._finish(run_id, status="failed", error=str(error)[:1000])
        return run_id

    async def _execute(self, run_id: uuid.UUID) -> None:
        async with self._sessions() as session:
            run = await session.get(EvalRun, run_id)
            prompt = await session.get(Prompt, run.prompt_id)
            dataset = await session.scalar(select(EvalDataset).where(EvalDataset.id == run.dataset_id))
            cases = list(await session.scalars(select(EvalCase).where(EvalCase.dataset_id == dataset.id)
                                               .order_by(EvalCase.position)))
            versions, models, scorer, prompt_name = list(run.versions), list(run.models), dict(dataset.scorer), prompt.name

        api_key = await self._redis.get(run_key_name(run_id))
        if not api_key:
            raise RuntimeError("The run's temporary API key has expired; start a new run.")

        limit = asyncio.Semaphore(self._concurrency)

        async def one(case: EvalCase, version: int, model: str) -> EvalResult:
            async with limit:
                call = await self._call_with_retry(api_key, {
                    "model": model,
                    "prompt": {"id": prompt_name, "version": str(version), "variables": case.variables},
                })
            error = call.error
            if error is None and call.model and call.model != model:
                error = f"answered by {call.model} (fallback), not {model}"
            return EvalResult(run_id=run_id, case_id=case.id, version=version, model=model, output=call.output,
                              passed=error is None and score(call.output, case.expected, scorer),
                              latency_ms=round(call.latency_ms, 1) if error is None else None,
                              cost_inr=call.cost_inr, total_tokens=call.total_tokens,
                              error=error, request_id=call.request_id)

        results = await asyncio.gather(*(one(c, v, m) for v in versions for m in models for c in cases))
        async with self._sessions() as session:
            session.add_all(results)
            await session.commit()
        await self._finish(run_id, status="done", summary=summarize(list(results)))

    async def _finish(self, run_id: uuid.UUID, *, status: str, summary: dict | None = None,
                      error: str | None = None) -> None:
        async with self._sessions() as session:
            run = await session.get(EvalRun, run_id)
            run.status, run.summary, run.error, run.finished_at = status, summary, error, datetime.now(UTC)
            if run.api_key_id:  # the temporary key only lives as long as the run
                await session.execute(update(ApiKey).where(ApiKey.id == run.api_key_id).values(is_active=False))
            await session.commit()
        await bump_auth_version(self._redis)  # gateways stop accepting the revoked temporary key at once
        try:
            await self._redis.delete(run_key_name(run_id))
        except Exception:
            pass
