"""A/B experiments (admin), Step 19.

    POST /api/ab-tests              start one: {team_id, name, control_model, variant_model, variant_percent}
    GET  /api/ab-tests?team_id=     list, newest first (running and stopped), each with its verdict
    GET  /api/ab-tests/{id}         one experiment with its online metrics per arm and the verdict
    POST /api/ab-tests/{id}/stop    stop it: traffic goes back to the team's normal routing; results stay

Starting or stopping bumps the auth version: the gateway carries a team's experiment in its auth cache,
so the very next request follows the change.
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
from tomato.shared.models import ABTest, Team
from tomato.traces.ab_report import experiment_report

router = APIRouter(prefix="/api/ab-tests", tags=["A/B tests"], dependencies=[AdminDep])
MODEL_NAMES = [m.name for m in DEFAULT_MODELS]


class StartTest(BaseModel):
    team_id: uuid.UUID
    name: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,99}$", examples=["cheaper-model"])
    control_model: str = Field(examples=["gemini/flash-lite"])
    variant_model: str = Field(examples=["groq/gpt-oss-20b"])
    variant_percent: int = Field(default=50, ge=1, le=99, description="Share of 'auto' traffic sent to the variant")


@router.post("", status_code=201)
async def start_test(body: StartTest, session: SessionDep, request: Request) -> dict[str, Any]:
    for model in (body.control_model, body.variant_model):
        if model not in MODEL_NAMES:
            raise InvalidRequestError(f"Unknown model {model!r}. Choose from: {', '.join(MODEL_NAMES)}.", code="invalid_model")
    if body.control_model == body.variant_model:
        raise InvalidRequestError("Control and variant must be different models.", code="invalid_ab_test")
    if await session.get(Team, body.team_id) is None:
        raise NotFoundError(f"No team with id {body.team_id}.")
    test = ABTest(team_id=body.team_id, name=body.name, control_model=body.control_model,
                  variant_model=body.variant_model, variant_percent=body.variant_percent)
    session.add(test)
    try:
        await session.commit()
    except IntegrityError:
        # the partial unique index: one RUNNING experiment per team
        raise ConflictError("This team already runs an A/B test. Stop it first.", code="ab_test_running")
    await bump_auth_version(request.app.state.redis)
    return await experiment_report(session, test.id)


@router.get("")
async def list_tests(session: SessionDep, team_id: uuid.UUID | None = None) -> dict[str, Any]:
    query = select(ABTest.id).order_by(ABTest.created_at.desc()).limit(100)
    if team_id is not None:
        query = query.where(ABTest.team_id == team_id)
    ids = (await session.execute(query)).scalars().all()
    return {"data": [await experiment_report(session, i) for i in ids]}


@router.get("/{test_id}")
async def get_test(test_id: uuid.UUID, session: SessionDep) -> dict[str, Any]:
    report = await experiment_report(session, test_id)
    if report is None:
        raise NotFoundError(f"No A/B test with id {test_id}.")
    return report


@router.post("/{test_id}/stop")
async def stop_test(test_id: uuid.UUID, session: SessionDep, request: Request) -> dict[str, Any]:
    test = await session.get(ABTest, test_id)
    if test is None:
        raise NotFoundError(f"No A/B test with id {test_id}.")
    if test.status == "running":
        test.status, test.stopped_at = "stopped", datetime.now(UTC)
        await session.commit()
        await bump_auth_version(request.app.state.redis)
    return await experiment_report(session, test_id)
