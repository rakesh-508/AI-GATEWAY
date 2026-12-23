"""Dashboard numbers (M7), computed in Postgres from the traces table.

    summary(minutes=60)  → requests, p50/p95 latency, p95 gateway overhead, error rate,
                           cache hit rate, fallback rate, total spend
    spend_by_team(...)   → ₹, tokens and requests per team
    recent(...)          → the latest traces, for the trace list / "show me this request"

percentile_cont(0.95) = "95% of requests were faster than this". p95 shows the slow tail that an
average hides: 19 requests at 200 ms and 1 at 10 s average 690 ms, but p95 is ~10 s.
Error rate counts 5xx and 429 (the platform failed or refused). A 400 is the caller's own mistake.
"""

from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

_SUMMARY = text("""
    SELECT count(*)                                                            AS requests,
           percentile_cont(0.5)  WITHIN GROUP (ORDER BY latency_ms)            AS p50_ms,
           percentile_cont(0.95) WITHIN GROUP (ORDER BY latency_ms)            AS p95_ms,
           percentile_cont(0.95) WITHIN GROUP (ORDER BY overhead_ms)           AS p95_overhead_ms,
           avg(CASE WHEN status_code >= 500 OR status_code = 429 THEN 1.0 ELSE 0 END) AS error_rate,
           avg(CASE WHEN cache_hit THEN 1.0 ELSE 0 END)                        AS cache_hit_rate,
           avg(CASE WHEN fallback THEN 1.0 ELSE 0 END)                         AS fallback_rate,
           coalesce(sum(cost_inr), 0)                                          AS spend_inr
    FROM traces
    WHERE created_at >= :since AND (CAST(:team_id AS uuid) IS NULL OR team_id = CAST(:team_id AS uuid))
""")

_SPEND_BY_TEAM = text("""
    SELECT team_id, max(team_name) AS team_name, count(*) AS requests,
           sum(total_tokens) AS tokens, coalesce(sum(cost_inr), 0) AS spend_inr
    FROM traces
    WHERE created_at >= :since
    GROUP BY team_id
    ORDER BY spend_inr DESC
""")

_RECENT = text("""
    SELECT id, created_at, team_name, model, provider, status_code, error_code, latency_ms,
           total_tokens, cost_inr, cache_hit, fallback, attempts, pii_redacted, input_preview, output_preview
    FROM traces
    WHERE (CAST(:team_id AS uuid) IS NULL OR team_id = CAST(:team_id AS uuid))
    ORDER BY created_at DESC
    LIMIT :limit
""")


def _since(minutes: int) -> datetime:
    return datetime.now(UTC) - timedelta(minutes=minutes)


async def summary(session: AsyncSession, minutes: int = 60, team_id: str | None = None) -> dict[str, Any]:
    row = (await session.execute(_SUMMARY, {"since": _since(minutes), "team_id": team_id})).mappings().one()
    return {k: (float(v) if v is not None and k != "requests" else v) for k, v in row.items()}


async def spend_by_team(session: AsyncSession, minutes: int = 24 * 60) -> list[dict[str, Any]]:
    rows = (await session.execute(_SPEND_BY_TEAM, {"since": _since(minutes)})).mappings().all()
    return [{**r, "team_id": str(r["team_id"]) if r["team_id"] else None, "spend_inr": float(r["spend_inr"])} for r in rows]


async def recent(session: AsyncSession, limit: int = 50, team_id: str | None = None) -> list[dict[str, Any]]:
    rows = (await session.execute(_RECENT, {"limit": limit, "team_id": team_id})).mappings().all()
    return [dict(r) for r in rows]
