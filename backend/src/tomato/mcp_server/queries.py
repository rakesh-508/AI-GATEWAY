"""Read-only questions about the platform, answered from Postgres (traces, teams, prompts, evals).

These are the MCP server's tools without the MCP part, so they can be tested directly. They answer
questions like "which team spent the most yesterday?" or "what's failing right now?".

Periods are CALENDAR periods in IST (Tomato is an Indian company): "yesterday" means yesterday 00:00 to
today 00:00 India time, not "the last 24 hours". Every answer says which window it used.
"""

import uuid
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Literal

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from tomato.shared.errors import NotFoundError
from tomato.shared.models import ABTest, ApiKey, ShadowTest, EvalRun, Prompt, PromptPromotion, PromptVersion, Team

IST = timezone(timedelta(hours=5, minutes=30))
Period = Literal["today", "yesterday", "last_24_hours", "last_7_days", "this_month"]


def period_window(period: Period, now: datetime | None = None) -> tuple[datetime, datetime]:
    """[start, end) in UTC for a period named in IST."""
    now_ist = (now or datetime.now(UTC)).astimezone(IST)
    midnight = now_ist.replace(hour=0, minute=0, second=0, microsecond=0)
    windows = {
        "today": (midnight, now_ist),
        "yesterday": (midnight - timedelta(days=1), midnight),
        "last_24_hours": (now_ist - timedelta(hours=24), now_ist),
        "last_7_days": (now_ist - timedelta(days=7), now_ist),
        "this_month": (midnight.replace(day=1), now_ist),
    }
    if period not in windows:
        raise ValueError(f"Unknown period {period!r}. Use one of: {', '.join(windows)}.")
    start, end = windows[period]
    return start.astimezone(UTC), end.astimezone(UTC)


def _window(period: Period) -> dict[str, Any]:
    start, end = period_window(period)
    return {"period": period, "from_ist": start.astimezone(IST).isoformat(timespec="minutes"),
            "to_ist": end.astimezone(IST).isoformat(timespec="minutes"), "start": start, "end": end}


def _clean(row: Any) -> dict[str, Any]:
    """Decimals → floats, UUIDs → strings, datetimes → ISO text: what JSON (and an LLM) can read. Nested too."""
    return {k: _value(v) for k, v in dict(row).items()}


def _value(v: Any) -> Any:
    if isinstance(v, Decimal):
        return round(float(v), 6)
    if isinstance(v, float):
        return round(v, 3)
    if isinstance(v, uuid.UUID):
        return str(v)
    if isinstance(v, datetime):
        return v.astimezone(IST).isoformat(timespec="seconds")
    if isinstance(v, dict):
        return _clean(v)
    if isinstance(v, list):
        return [_value(x) for x in v]
    return v


def _public(window: dict[str, Any]) -> dict[str, Any]:
    return {k: window[k] for k in ("period", "from_ist", "to_ist")}


async def _team_id(session: AsyncSession, team_name: str | None) -> str | None:
    if not team_name:
        return None
    team = (await session.execute(select(Team).where(Team.name == team_name))).scalar_one_or_none()
    if team is None:
        # real teams first: the automated test hook makes many "eval-…" teams that would bury them
        names = (await session.execute(select(Team.name).order_by(Team.name.like("eval-%"), Team.name).limit(15))).scalars().all()
        raise NotFoundError(f"No team named {team_name!r}. Some teams: {', '.join(names)}.")
    return str(team.id)


# ---------------------------------------------------------------------------------------------- spend

_SPEND = text("""
    SELECT coalesce(max(team_name), '(no team)') AS team, count(*) AS requests,
           coalesce(sum(total_tokens), 0) AS tokens, coalesce(sum(cost_inr), 0) AS spend_inr
    FROM traces
    WHERE created_at >= :start AND created_at < :end
    GROUP BY team_id
    ORDER BY spend_inr DESC, requests DESC
    LIMIT :top
""")


async def spend_by_team(session: AsyncSession, period: Period = "yesterday", top: int = 5) -> dict[str, Any]:
    w = _window(period)
    rows = (await session.execute(_SPEND, {"start": w["start"], "end": w["end"], "top": max(1, min(top, 50))})).mappings()
    teams = [_clean(r) for r in rows]
    return {**_public(w), "currency": "INR", "teams": teams,
            "top_team": teams[0]["team"] if teams else None,
            "note": "Spend = what providers billed, from the per-request traces." if teams else "No requests in this period."}


# ----------------------------------------------------------------------------------- latency + errors

_HEALTH = text("""
    SELECT count(*) AS requests,
           percentile_cont(0.5)  WITHIN GROUP (ORDER BY latency_ms)  AS p50_ms,
           percentile_cont(0.95) WITHIN GROUP (ORDER BY latency_ms)  AS p95_ms,
           percentile_cont(0.95) WITHIN GROUP (ORDER BY overhead_ms) AS p95_gateway_overhead_ms,
           avg(CASE WHEN status_code >= 500 OR status_code = 429 THEN 1.0 ELSE 0 END) AS error_rate,
           avg(CASE WHEN cache_hit THEN 1.0 ELSE 0 END) AS cache_hit_rate,
           avg(CASE WHEN fallback THEN 1.0 ELSE 0 END)  AS fallback_rate,
           coalesce(sum(cost_inr), 0) AS spend_inr
    FROM traces
    WHERE created_at >= :start AND created_at < :end
      AND (CAST(:team_id AS uuid) IS NULL OR team_id = CAST(:team_id AS uuid))
""")

_BY_MODEL = text("""
    SELECT coalesce(model, '(none: refused before a model)') AS model, count(*) AS requests,
           percentile_cont(0.95) WITHIN GROUP (ORDER BY latency_ms) AS p95_ms,
           avg(CASE WHEN status_code >= 500 OR status_code = 429 THEN 1.0 ELSE 0 END) AS error_rate,
           coalesce(sum(cost_inr), 0) AS spend_inr
    FROM traces
    WHERE created_at >= :start AND created_at < :end
      AND (CAST(:team_id AS uuid) IS NULL OR team_id = CAST(:team_id AS uuid))
    GROUP BY 1 ORDER BY requests DESC
""")


async def latency_and_errors(session: AsyncSession, period: Period = "today", team_name: str | None = None) -> dict[str, Any]:
    w = _window(period)
    params = {"start": w["start"], "end": w["end"], "team_id": await _team_id(session, team_name)}
    summary = _clean((await session.execute(_HEALTH, params)).mappings().one())
    models = [_clean(r) for r in (await session.execute(_BY_MODEL, params)).mappings()]
    return {**_public(w), "team": team_name or "all teams", "summary": summary, "by_model": models,
            "note": "error_rate counts 5xx and 429 (the platform failed or refused); 400s are callers' mistakes."}


_ERRORS = text("""
    SELECT created_at, team_name AS team, model, status_code, error_code, error_message, attempts
    FROM traces
    WHERE status_code >= 400
      AND (CAST(:team_id AS uuid) IS NULL OR team_id = CAST(:team_id AS uuid))
    ORDER BY created_at DESC
    LIMIT :limit
""")


async def recent_errors(session: AsyncSession, limit: int = 10, team_name: str | None = None) -> dict[str, Any]:
    params = {"team_id": await _team_id(session, team_name), "limit": max(1, min(limit, 100))}
    rows = [_clean(r) for r in (await session.execute(_ERRORS, params)).mappings()]
    return {"team": team_name or "all teams", "errors": rows}


# ---------------------------------------------------------------------------------------------- cache

_CACHE = text("""
    SELECT coalesce(max(team_name), '(no team)') AS team, count(*) AS requests,
           sum(CASE WHEN cache_hit THEN 1 ELSE 0 END) AS cache_hits,
           avg(CASE WHEN cache_hit THEN 1.0 ELSE 0 END) AS hit_rate
    FROM traces
    WHERE created_at >= :start AND created_at < :end AND status_code < 400
    GROUP BY team_id ORDER BY requests DESC
""")


async def cache_hit_rates(session: AsyncSession, period: Period = "last_7_days") -> dict[str, Any]:
    w = _window(period)
    rows = [_clean(r) for r in (await session.execute(_CACHE, {"start": w["start"], "end": w["end"]})).mappings()]
    return {**_public(w), "teams": rows}


# ---------------------------------------------------------------------------------------------- teams

_TEAM_MONTH = text("""
    SELECT count(*) AS requests, coalesce(sum(total_tokens), 0) AS tokens, coalesce(sum(cost_inr), 0) AS spend_inr
    FROM traces WHERE team_id = CAST(:team_id AS uuid) AND created_at >= :start AND created_at < :end
""")


async def list_teams(session: AsyncSession) -> dict[str, Any]:
    teams = (await session.execute(select(Team).order_by(Team.created_at))).scalars().all()
    return {"count": len(teams), "teams": [
        {"name": t.name, "routing_policy": t.routing_policy,
         "budget_inr": float(t.budget_inr) if t.budget_inr is not None else None,
         "token_budget": t.token_budget, "blocked_topics": list(t.blocked_topics or [])} for t in teams]}


async def team_overview(session: AsyncSession, team_name: str) -> dict[str, Any]:
    team_id = await _team_id(session, team_name)
    team = await session.get(Team, uuid.UUID(team_id))
    w = _window("this_month")
    month = _clean((await session.execute(_TEAM_MONTH, {"team_id": team_id, "start": w["start"], "end": w["end"]})).mappings().one())
    budget = float(team.budget_inr) if team.budget_inr is not None else None
    return {
        "team": team.name, "routing_policy": team.routing_policy, "blocked_topics": list(team.blocked_topics or []),
        "cache": {"enabled": team.cache_enabled, "threshold": team.cache_threshold, "ttl_s": team.cache_ttl_s},
        "budget_inr": budget, "token_budget": team.token_budget,
        "this_month": {**month, "budget_used_pct": round(100 * month["spend_inr"] / budget, 2) if budget else None},
        "active_keys": await session.scalar(
            select(func.count()).select_from(ApiKey).where(ApiKey.team_id == team.id, ApiKey.is_active.is_(True))),
    }


# -------------------------------------------------------------------------------------- prompts + evals

async def prompts_overview(session: AsyncSession, team_name: str) -> dict[str, Any]:
    team_id = uuid.UUID(await _team_id(session, team_name))
    prompts = (await session.execute(select(Prompt).where(Prompt.team_id == team_id).order_by(Prompt.name))).scalars().all()
    out = []
    for p in prompts:
        last = (await session.execute(select(PromptPromotion).where(PromptPromotion.prompt_id == p.id)
                                      .order_by(PromptPromotion.created_at.desc()).limit(1))).scalar_one_or_none()
        versions = await session.scalar(select(func.count()).select_from(PromptVersion).where(PromptVersion.prompt_id == p.id))
        out.append({"name": p.name, "live_version": p.live_version, "versions": versions,
                    "last_change": None if last is None else {
                        "from": last.from_version, "to": last.to_version, "reason": last.reason,
                        "at": last.created_at.astimezone(IST).isoformat(timespec="seconds")}})
    return {"team": team_name, "prompts": out}


async def latest_eval(session: AsyncSession, team_name: str, prompt_name: str) -> dict[str, Any]:
    team_id = uuid.UUID(await _team_id(session, team_name))
    prompt = (await session.execute(select(Prompt).where(Prompt.team_id == team_id, Prompt.name == prompt_name))).scalar_one_or_none()
    if prompt is None:
        raise NotFoundError(f"Team {team_name!r} has no prompt named {prompt_name!r}.")
    run = (await session.execute(select(EvalRun).where(EvalRun.prompt_id == prompt.id)
                                 .order_by(EvalRun.created_at.desc()).limit(1))).scalar_one_or_none()
    if run is None:
        return {"prompt": prompt_name, "live_version": prompt.live_version, "latest_run": None}
    return {"prompt": prompt_name, "live_version": prompt.live_version, "latest_run": {
        "status": run.status, "versions": run.versions, "models": run.models,
        "created_at": run.created_at.astimezone(IST).isoformat(timespec="seconds"),
        "summary": run.summary, "error": run.error}}


# ------------------------------------------------------------------------------------------ A/B tests

async def ab_test_results(session: AsyncSession, team_name: str) -> dict[str, Any]:
    """The team's running A/B test, or its latest one: online metrics per arm and the verdict."""
    from tomato.traces.ab_report import experiment_report  # local: keeps this module light to import

    team_id = uuid.UUID(await _team_id(session, team_name))
    test_id = (await session.execute(select(ABTest.id).where(ABTest.team_id == team_id)
                                     .order_by((ABTest.status == "running").desc(), ABTest.created_at.desc())
                                     .limit(1))).scalar_one_or_none()
    if test_id is None:
        return {"team": team_name, "ab_test": None, "note": "This team has never run an A/B test."}
    report = await experiment_report(session, test_id)
    return {"team": team_name, "ab_test": _clean(report)}


# ------------------------------------------------------------------------------------------ shadow tests

async def shadow_results(session: AsyncSession, team_name: str) -> dict[str, Any]:
    """The team's running shadow test, or its latest: production vs candidate on the same real requests."""
    from tomato.traces.shadow_report import shadow_report  # local: keeps this module light to import

    team_id = uuid.UUID(await _team_id(session, team_name))
    test_id = (await session.execute(select(ShadowTest.id).where(ShadowTest.team_id == team_id)
                                     .order_by((ShadowTest.status == "running").desc(), ShadowTest.created_at.desc())
                                     .limit(1))).scalar_one_or_none()
    if test_id is None:
        return {"team": team_name, "shadow_test": None, "note": "This team has never run a shadow test."}
    return {"team": team_name, "shadow_test": _clean(await shadow_report(session, test_id))}
