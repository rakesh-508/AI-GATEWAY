"""Shadow tests (admin), G3.

    POST /api/shadow-tests              start: {team_id, name, candidate_model, sample_percent}
    GET  /api/shadow-tests?team_id=     list, newest first, each with its comparison report
    GET  /api/shadow-tests/{id}         one comparison report (agreement, speed, cost, disagreements, verdict)
    POST /api/shadow-tests/{id}/stop    stop copying; the results stay

Starting or stopping bumps the auth version: gateways carry the team's shadow test in their auth cache.
"""

import uuid
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from tomato.control_plane.deps import AdminDep, SessionDep
from tomato.gateway.catalog import DEFAULT_MODELS
from tomato.shared.auth_version import bump as bump_auth_version
from tomato.shared.errors import ConflictError, InvalidRequestError, NotFoundError
from tomato.shared.models import ShadowTest, Team
from tomato.traces.shadow_report import shadow_report

router = APIRouter(prefix="/api/shadow-tests", tags=["Shadow tests"], dependencies=[AdminDep])
MODEL_NAMES = [m.name for m in DEFAULT_MODELS]


class StartShadow(BaseModel):
    team_id: uuid.UUID
    name: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,99}$", examples=["try-flash-lite"])
    candidate_model: str = Field(examples=["gemini/flash-lite"])
    sample_percent: int = Field(default=10, ge=1, le=100, description="Share of the team's requests copied")


@router.post("", status_code=201)
async def start_shadow(body: StartShadow, session: SessionDep, request: Request) -> dict[str, Any]:
    if body.candidate_model not in MODEL_NAMES:
        raise InvalidRequestError(f"Unknown model {body.candidate_model!r}. Choose from: {', '.join(MODEL_NAMES)}.",
                                  code="invalid_model")
    if await session.get(Team, body.team_id) is None:
        raise NotFoundError(f"No team with id {body.team_id}.")
    test = ShadowTest(team_id=body.team_id, name=body.name, candidate_model=body.candidate_model,
                      sample_percent=body.sample_percent)
    session.add(test)
    try:
        await session.commit()
    except IntegrityError:
        raise ConflictError("This team already runs a shadow test. Stop it first.", code="shadow_test_running")
    await bump_auth_version(request.app.state.redis)
    return await shadow_report(session, test.id)


@router.get("")
async def list_shadows(session: SessionDep, team_id: uuid.UUID | None = None) -> dict[str, Any]:
    query = select(ShadowTest.id).order_by(ShadowTest.created_at.desc()).limit(100)
    if team_id is not None:
        query = query.where(ShadowTest.team_id == team_id)
    ids = (await session.execute(query)).scalars().all()
    return {"data": [await shadow_report(session, i) for i in ids]}


@router.get("/{test_id}")
async def get_shadow(test_id: uuid.UUID, session: SessionDep) -> dict[str, Any]:
    report = await shadow_report(session, test_id)
    if report is None:
        raise NotFoundError(f"No shadow test with id {test_id}.")
    return report


@router.post("/{test_id}/stop")
async def stop_shadow(test_id: uuid.UUID, session: SessionDep, request: Request) -> dict[str, Any]:
    test = await session.get(ShadowTest, test_id)
    if test is None:
        raise NotFoundError(f"No shadow test with id {test_id}.")
    if test.status == "running":
        test.status, test.stopped_at = "stopped", datetime.now(UTC)
        await session.commit()
        await bump_auth_version(request.app.state.redis)
    return await shadow_report(session, test_id)
