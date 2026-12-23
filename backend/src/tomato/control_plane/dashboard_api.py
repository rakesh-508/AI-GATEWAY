"""Dashboard and traces (admin), M7. All numbers are computed in Postgres from the traces table.

    GET /api/dashboard?minutes=60&team_id=…   one call = everything the dashboard page shows:
        summary (requests, p50/p95 latency, p95 gateway overhead, error rate, cache hit rate, ₹),
        timeseries (per bucket, for the charts), spend by team, per-model breakdown
    GET /api/traces?team_id=…&session_id=…    the latest traces (session_id = one refund-agent chat)
    GET /api/traces/{id}                      one full trace (id = the X-Request-Id header)
"""

import uuid

from fastapi import APIRouter, Query

from tomato.control_plane.deps import AdminDep, SessionDep
from tomato.shared.errors import NotFoundError
from tomato.traces import queries

router = APIRouter(prefix="/api", tags=["dashboard"], dependencies=[AdminDep])


def bucket_for(minutes: int) -> int:
    """About 60 points per chart, whatever the window: 1 h → 1 min buckets, 24 h → 24 min, 7 d → ~3 h."""
    return max(60, minutes)  # window in seconds / 60 points = minutes


@router.get("/dashboard")
async def dashboard(session: SessionDep, minutes: int = Query(60, ge=1, le=60 * 24 * 31),
                    team_id: uuid.UUID | None = None) -> dict:
    team = str(team_id) if team_id else None
    bucket_s = bucket_for(minutes)
    return {
        "window_minutes": minutes,
        "bucket_seconds": bucket_s,
        "summary": await queries.summary(session, minutes, team),
        "timeseries": await queries.timeseries(session, minutes, bucket_s, team),
        "spend_by_team": await queries.spend_by_team(session, minutes),
        "by_model": await queries.by_model(session, minutes, team),
    }


@router.get("/traces")
async def list_traces(session: SessionDep, team_id: uuid.UUID | None = None,
                      session_id: str | None = Query(None, max_length=64),
                      limit: int = Query(50, ge=1, le=500)) -> dict:
    return {"data": await queries.recent(session, limit, str(team_id) if team_id else None, session_id)}


@router.get("/traces/{trace_id}")
async def get_trace(trace_id: uuid.UUID, session: SessionDep) -> dict:
    trace = await queries.get_trace(session, str(trace_id))
    if trace is None:
        raise NotFoundError(f"No trace with id {trace_id}. (Traces appear a second or two after the request.)")
    return trace
