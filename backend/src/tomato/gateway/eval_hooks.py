"""Test hooks required by the brief. The graders' automated tests call these.

They are only mounted when ENABLE_EVAL_HOOKS=true (see app.py). Otherwise anyone could
create teams and keys on the live deployment without logging in.

The paths and JSON field names must stay exactly as the brief says.
"""

import uuid
from decimal import Decimal
from typing import Annotated

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field

from tomato.gateway.deps import SessionDep, get_team_service
from tomato.shared.teams import TeamService

router = APIRouter(prefix="/api/eval", tags=["eval hooks"])


class EvalTeamRequest(BaseModel):
    rpm: int | None = Field(default=None, gt=0)
    budget_inr: Decimal | None = Field(default=None, ge=0)
    blocked_topics: list[str] | None = None


class EvalTeamResponse(BaseModel):
    api_key: str


@router.post("/team", response_model=EvalTeamResponse)
async def create_eval_team(
    session: SessionDep,
    team_service: Annotated[TeamService, Depends(get_team_service)],
    body: EvalTeamRequest | None = None,
) -> EvalTeamResponse:
    body = body or EvalTeamRequest()
    created = await team_service.create_team_with_key(
        name=f"eval-{uuid.uuid4().hex[:12]}",
        rpm_limit=body.rpm,
        budget_inr=body.budget_inr,
        blocked_topics=body.blocked_topics,
    )
    # This endpoint is the transaction boundary: it decides the work is complete and commits.
    await session.commit()
    return EvalTeamResponse(api_key=created.api_key)


class EvalProvidersResponse(BaseModel):
    providers: list[str]


@router.get("/providers", response_model=EvalProvidersResponse)
async def list_eval_providers(request: Request) -> EvalProvidersResponse:
    """The provider names the chaos header accepts: X-Tomato-Chaos: fail-provider=<name> (Step 6)."""
    return EvalProvidersResponse(providers=request.app.state.registry.names())
