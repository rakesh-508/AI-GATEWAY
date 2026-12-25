"""A/B experiment results ("online metrics"), computed from real traffic: traces + user feedback.

Per arm (control / variant):
    requests, p50/p95 latency, error rate, ₹ per request, tokens per request, fallback rate,
    feedback count and 👍 rate (from POST /v1/feedback)

Verdict: is a difference real or just luck? Two rates (errors, 👍) are compared with a two-proportion
z-test: with few requests, 2 errors vs 0 can happen by chance; with 1,000 each, 2% vs 0% is real.
    p < 0.05 → "significant" (less than a 5% chance that luck alone made this difference)
Latency and cost are shown as plain % differences: they don't decide by themselves, but once quality
is equal they are the reason to switch ("variant is 60% cheaper with no measurable quality loss").

Until each arm has MIN_REQUESTS answered requests the verdict is "collecting data": early numbers swing.
"""

import math
import uuid
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from tomato.shared.models import ABTest

MIN_REQUESTS = 30   # per arm, before any verdict
MIN_FEEDBACK = 20   # per arm, before judging quality from 👍/👎
SIGNIFICANT = 0.05

_ARMS = text("""
    SELECT t.ab_arm AS arm,
           count(*) AS requests,
           percentile_cont(0.5)  WITHIN GROUP (ORDER BY t.latency_ms) AS p50_ms,
           percentile_cont(0.95) WITHIN GROUP (ORDER BY t.latency_ms) AS p95_ms,
           sum(CASE WHEN t.status_code >= 500 OR t.status_code = 429 THEN 1 ELSE 0 END) AS errors,
           avg(t.cost_inr) AS cost_per_request_inr,
           coalesce(sum(t.cost_inr), 0) AS spend_inr,
           avg(t.total_tokens) AS tokens_per_request,
           avg(CASE WHEN t.fallback THEN 1.0 ELSE 0 END) AS fallback_rate,
           count(f.score) AS feedback,
           sum(CASE WHEN f.score = 1 THEN 1 ELSE 0 END) AS thumbs_up
    FROM traces t
    LEFT JOIN trace_feedback f ON f.request_id = t.id AND f.team_id = t.team_id
    WHERE t.ab_test_id = :id
    GROUP BY t.ab_arm
""")


def two_proportion_p_value(x1: int, n1: int, x2: int, n2: int) -> float:
    """Two-sided p-value for "rate 1 differs from rate 2". 1.0 when there's nothing to compare."""
    if n1 == 0 or n2 == 0:
        return 1.0
    pooled = (x1 + x2) / (n1 + n2)
    se = math.sqrt(pooled * (1 - pooled) * (1 / n1 + 1 / n2))
    if se == 0:
        return 1.0
    z = abs(x2 / n2 - x1 / n1) / se
    return math.erfc(z / math.sqrt(2))  # = 2 × (1 − Φ(|z|))


def _arm(row: dict[str, Any] | None) -> dict[str, Any]:
    if row is None:
        return {"requests": 0, "p50_ms": None, "p95_ms": None, "errors": 0, "error_rate": None,
                "cost_per_request_inr": None, "spend_inr": 0.0, "tokens_per_request": None, "fallback_rate": None,
                "feedback": 0, "thumbs_up": 0, "thumbs_up_rate": None}
    n, fb = int(row["requests"]), int(row["feedback"])
    num = lambda v, d=3: round(float(v), d) if v is not None else None  # noqa: E731
    return {"requests": n, "p50_ms": num(row["p50_ms"], 1), "p95_ms": num(row["p95_ms"], 1),
            "errors": int(row["errors"]), "error_rate": num(int(row["errors"]) / n, 4) if n else None,
            "cost_per_request_inr": num(row["cost_per_request_inr"], 6), "spend_inr": num(row["spend_inr"], 6),
            "tokens_per_request": num(row["tokens_per_request"], 1), "fallback_rate": num(row["fallback_rate"], 4),
            "feedback": fb, "thumbs_up": int(row["thumbs_up"]), "thumbs_up_rate": num(int(row["thumbs_up"]) / fb, 4) if fb else None}


def _pct_change(control: float | None, variant: float | None) -> float | None:
    if not control or variant is None:
        return None
    return round(100 * (variant - control) / control, 1)


def verdict(control: dict[str, Any], variant: dict[str, Any]) -> dict[str, Any]:
    """Plain-English decision + the numbers behind it."""
    if control["requests"] < MIN_REQUESTS or variant["requests"] < MIN_REQUESTS:
        return {"decision": "collecting_data",
                "summary": f"Not enough traffic yet: each arm needs {MIN_REQUESTS} requests "
                           f"(control {control['requests']}, variant {variant['requests']})."}

    errors_p = two_proportion_p_value(control["errors"], control["requests"], variant["errors"], variant["requests"])
    quality_judged = control["feedback"] >= MIN_FEEDBACK and variant["feedback"] >= MIN_FEEDBACK
    quality_p = (two_proportion_p_value(control["thumbs_up"], control["feedback"], variant["thumbs_up"], variant["feedback"])
                 if quality_judged else None)
    cost = _pct_change(control["cost_per_request_inr"], variant["cost_per_request_inr"])
    latency = _pct_change(control["p50_ms"], variant["p50_ms"])
    facts = {"error_rate_p_value": round(errors_p, 4), "thumbs_up_p_value": round(quality_p, 4) if quality_p is not None else None,
             "cost_change_pct": cost, "p50_latency_change_pct": latency}

    worse_errors = errors_p < SIGNIFICANT and variant["error_rate"] > control["error_rate"]
    if worse_errors:
        return {"decision": "keep_control", **facts,
                "summary": f"The variant fails more often ({variant['error_rate']:.1%} vs {control['error_rate']:.1%}, p={errors_p:.3f})."}
    if quality_p is not None and quality_p < SIGNIFICANT:
        better = variant["thumbs_up_rate"] > control["thumbs_up_rate"]
        return {"decision": "switch_to_variant" if better else "keep_control", **facts,
                "summary": f"Users rate the {'variant' if better else 'control'} higher "
                           f"(👍 {variant['thumbs_up_rate']:.0%} vs {control['thumbs_up_rate']:.0%}, p={quality_p:.3f})."}
    quality_note = ("no measurable difference in user ratings" if quality_judged
                    else f"too little feedback to judge quality (need {MIN_FEEDBACK} ratings per arm)")
    tradeoffs = ", ".join(x for x in [
        f"{abs(cost):.0f}% {'cheaper' if cost < 0 else 'more expensive'}" if cost is not None and abs(cost) >= 1 else None,
        f"{abs(latency):.0f}% {'faster' if latency < 0 else 'slower'} (p50)" if latency is not None and abs(latency) >= 1 else None,
    ] if x) or "about the same cost and speed"
    decision = ("switch_to_variant" if quality_judged and (cost or 0) < 0 and (latency or 0) <= 10 else "no_clear_winner")
    return {"decision": decision, **facts,
            "summary": f"No significant difference in errors; {quality_note}. The variant is {tradeoffs}."}


async def experiment_report(session: AsyncSession, ab_test_id: uuid.UUID) -> dict[str, Any] | None:
    test = await session.get(ABTest, ab_test_id)
    if test is None:
        return None
    rows = {r["arm"]: dict(r) for r in (await session.execute(_ARMS, {"id": ab_test_id})).mappings()}
    control, variant = _arm(rows.get("control")), _arm(rows.get("variant"))
    return {
        "id": str(test.id), "team_id": str(test.team_id), "name": test.name, "status": test.status,
        "control_model": test.control_model, "variant_model": test.variant_model,
        "variant_percent": test.variant_percent, "created_at": test.created_at, "stopped_at": test.stopped_at,
        "arms": {"control": {"model": test.control_model, **control}, "variant": {"model": test.variant_model, **variant}},
        "verdict": verdict(control, variant),
    }
