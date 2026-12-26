"""G3 comparison report: production model vs shadow candidate, on the same real requests.

    copies            how many requests were copied; how many the candidate failed (and why)
    agreement         share of copies where the candidate said the same thing:
                        exact match, or meaning similarity ≥ 0.90, or (no embedder) wording similarity ≥ 0.70
    speed             p50 / p95 provider latency, production vs candidate (same requests: a fair race)
    cost              ₹ on the copied requests, production vs candidate → "switching would cost X% less/more"
    disagreements     the 5 least similar answer pairs, side by side (PII-redacted), to read by hand

Verdict: collecting_data (< 20 answered copies) · not_ready (fails > 5%, or agrees < 75%) ·
looks_good (agrees ≥ 90%) · needs_review (in between: read the disagreements).
"""

import uuid
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from tomato.shared.models import ShadowTest

AGREE_SIMILARITY = 0.90   # meaning (embedding cosine)
AGREE_TEXT = 0.70         # wording, used only when there is no embedding
MIN_ANSWERED = 20
MAX_ERROR_RATE = 0.05
GOOD_AGREEMENT, POOR_AGREEMENT = 0.90, 0.75

# coalesce(..., false): a missing similarity must count as "no", not "unknown"; otherwise NOT (...) is also
# unknown and that row would drop out of BOTH the agreements and the disagreements.
_AGREES = f"""(coalesce(r.exact_match, false) OR coalesce(r.similarity >= {AGREE_SIMILARITY}, false)
               OR (r.similarity IS NULL AND coalesce(r.text_similarity >= {AGREE_TEXT}, false)))"""

_SUMMARY = text(f"""
SELECT count(*)                                                       AS copies,
       count(*) FILTER (WHERE r.status = 'ok')                         AS answered,
       count(*) FILTER (WHERE r.status = 'error')                      AS errors,
       count(*) FILTER (WHERE r.status = 'ok' AND {_AGREES})           AS agreed,
       count(*) FILTER (WHERE r.status = 'ok' AND r.exact_match)       AS exact,
       avg(r.similarity) FILTER (WHERE r.status = 'ok')                AS avg_similarity,
       avg(r.text_similarity) FILTER (WHERE r.status = 'ok')           AS avg_text_similarity,
       percentile_cont(0.5)  WITHIN GROUP (ORDER BY r.primary_latency_ms)   FILTER (WHERE r.status = 'ok') AS primary_p50,
       percentile_cont(0.95) WITHIN GROUP (ORDER BY r.primary_latency_ms)   FILTER (WHERE r.status = 'ok') AS primary_p95,
       percentile_cont(0.5)  WITHIN GROUP (ORDER BY r.candidate_latency_ms) FILTER (WHERE r.status = 'ok') AS candidate_p50,
       percentile_cont(0.95) WITHIN GROUP (ORDER BY r.candidate_latency_ms) FILTER (WHERE r.status = 'ok') AS candidate_p95,
       coalesce(sum(r.primary_cost_inr)   FILTER (WHERE r.status = 'ok'), 0) AS primary_cost,
       coalesce(sum(r.candidate_cost_inr) FILTER (WHERE r.status = 'ok'), 0) AS candidate_cost,
       avg(r.primary_tokens)   FILTER (WHERE r.status = 'ok')          AS primary_tokens,
       avg(r.candidate_tokens) FILTER (WHERE r.status = 'ok')          AS candidate_tokens,
       coalesce(sum(r.candidate_cost_inr), 0)                          AS shadow_spend
FROM shadow_results r WHERE r.shadow_test_id = :id
""")

_BY_MODEL = text(f"""
SELECT r.primary_model AS model, count(*) AS copies,
       count(*) FILTER (WHERE r.status = 'ok' AND {_AGREES}) AS agreed,
       count(*) FILTER (WHERE r.status = 'ok')               AS answered
FROM shadow_results r WHERE r.shadow_test_id = :id GROUP BY 1 ORDER BY 2 DESC
""")

_ERRORS = text("""
SELECT error_code, count(*) AS n FROM shadow_results
WHERE shadow_test_id = :id AND status = 'error' GROUP BY 1 ORDER BY 2 DESC
""")

_WORST = text(f"""
SELECT r.request_id, r.created_at, r.primary_model, r.similarity, r.text_similarity,
       r.primary_preview, r.candidate_preview
FROM shadow_results r
WHERE r.shadow_test_id = :id AND r.status = 'ok' AND NOT {_AGREES}
ORDER BY coalesce(r.similarity, r.text_similarity) ASC NULLS FIRST, r.created_at DESC
LIMIT 5
""")


def _num(value, digits=3):
    return round(float(value), digits) if value is not None else None


def _pct_change(before: float | None, after: float | None) -> float | None:
    if not before or after is None:
        return None
    return round(100 * (after - before) / before, 1)


def verdict(s: dict[str, Any]) -> dict[str, Any]:
    answered, copies = s["answered"], s["copies"]
    error_rate = s["errors"] / copies if copies else 0.0
    if answered < MIN_ANSWERED:
        return {"decision": "collecting_data",
                "summary": f"Not enough copies yet: {answered} answered, {MIN_ANSWERED} needed."}
    agreement = s["agreement_rate"]
    c, t = s["cost_change_pct"], s["p50_change_pct"]
    tradeoffs = ", ".join(x for x in [
        f"{abs(c):.0f}% {'cheaper' if c < 0 else 'more expensive'}" if c is not None and abs(c) >= 1 else None,
        f"{abs(t):.0f}% {'faster' if t < 0 else 'slower'} (p50)" if t is not None and abs(t) >= 1 else None,
    ] if x) or "about the same cost and speed"
    if error_rate > MAX_ERROR_RATE:
        return {"decision": "not_ready", "summary": f"The candidate failed {error_rate:.0%} of the copies. It is {tradeoffs}."}
    if agreement < POOR_AGREEMENT:
        return {"decision": "not_ready",
                "summary": f"The candidate gives a different answer too often (agrees on {agreement:.0%}). It is {tradeoffs}."}
    if agreement >= GOOD_AGREEMENT:
        return {"decision": "looks_good",
                "summary": f"The candidate agrees with production on {agreement:.0%} of real requests and is {tradeoffs}. "
                           "Next: an A/B test to measure real users' reaction."}
    return {"decision": "needs_review",
            "summary": f"The candidate agrees on {agreement:.0%}: read the disagreements before deciding. It is {tradeoffs}."}


async def shadow_report(session: AsyncSession, shadow_test_id: uuid.UUID) -> dict[str, Any] | None:
    test = await session.get(ShadowTest, shadow_test_id)
    if test is None:
        return None
    args = {"id": shadow_test_id}
    row = (await session.execute(_SUMMARY, args)).mappings().one()
    answered = int(row["answered"])
    primary_p50, candidate_p50 = _num(row["primary_p50"], 1), _num(row["candidate_p50"], 1)
    primary_cost, candidate_cost = float(row["primary_cost"]), float(row["candidate_cost"])
    summary = {
        "copies": int(row["copies"]), "answered": answered, "errors": int(row["errors"]),
        "error_rate": _num(int(row["errors"]) / int(row["copies"]), 4) if row["copies"] else None,
        "agreement_rate": _num(int(row["agreed"]) / answered, 4) if answered else None,
        "exact_match_rate": _num(int(row["exact"]) / answered, 4) if answered else None,
        "avg_similarity": _num(row["avg_similarity"], 4), "avg_text_similarity": _num(row["avg_text_similarity"], 4),
        "latency_ms": {"primary_p50": primary_p50, "primary_p95": _num(row["primary_p95"], 1),
                       "candidate_p50": candidate_p50, "candidate_p95": _num(row["candidate_p95"], 1)},
        "cost_inr": {"primary": _num(primary_cost, 6), "candidate": _num(candidate_cost, 6)},
        "tokens_per_request": {"primary": _num(row["primary_tokens"], 1), "candidate": _num(row["candidate_tokens"], 1)},
        "cost_change_pct": _pct_change(primary_cost, candidate_cost),
        "p50_change_pct": _pct_change(primary_p50, candidate_p50),
        "shadow_spend_inr": _num(row["shadow_spend"], 6),  # what the copies cost the PLATFORM (never the team)
    }
    return {
        "id": str(test.id), "team_id": str(test.team_id), "name": test.name, "status": test.status,
        "candidate_model": test.candidate_model, "sample_percent": test.sample_percent,
        "created_at": test.created_at, "stopped_at": test.stopped_at,
        "summary": summary,
        "by_primary_model": [{"model": r["model"], "copies": r["copies"],
                              "agreement_rate": _num(r["agreed"] / r["answered"], 4) if r["answered"] else None}
                             for r in (await session.execute(_BY_MODEL, args)).mappings()],
        "errors": {r["error_code"]: r["n"] for r in (await session.execute(_ERRORS, args)).mappings()},
        "disagreements": [{**dict(r), "request_id": str(r["request_id"])}
                          for r in (await session.execute(_WORST, args)).mappings()],
        "verdict": verdict(summary),
    }
