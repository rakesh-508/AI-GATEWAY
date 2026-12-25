"""Test hooks required by the brief. The graders' automated tests call these.

They are only mounted when ENABLE_EVAL_HOOKS=true (see app.py). Otherwise anyone could
create teams and keys on the live deployment without logging in.

On the live site they ARE on (graders need them), so two fences protect our free LLM quota:
- each IP may create at most EVAL_TEAM_MAX_PER_IP_PER_HOUR teams (429 after that);
- a team created without budget_inr gets EVAL_TEAM_DEFAULT_BUDGET_INR (₹5 = thousands of test calls).

The paths and JSON field names must stay exactly as the brief says.
"""

import time
import uuid
from decimal import Decimal
from typing import Annotated

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field
from redis.exceptions import RedisError

from tomato.gateway.deps import SessionDep, get_team_service
from tomato.shared.errors import RateLimitError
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
    request: Request,
    session: SessionDep,
    team_service: Annotated[TeamService, Depends(get_team_service)],
    body: EvalTeamRequest | None = None,
) -> EvalTeamResponse:
    body = body or EvalTeamRequest()
    settings = request.app.state.settings
    await _limit_per_ip(request, settings.eval_team_max_per_ip_per_hour)
    budget = body.budget_inr if body.budget_inr is not None else Decimal(str(settings.eval_team_default_budget_inr))
    created = await team_service.create_team_with_key(
        name=f"eval-{uuid.uuid4().hex[:12]}",
        rpm_limit=body.rpm,
        budget_inr=budget,
        blocked_topics=body.blocked_topics,
    )
    # This endpoint is the transaction boundary: it decides the work is complete and commits.
    await session.commit()
    return EvalTeamResponse(api_key=created.api_key)


async def _limit_per_ip(request: Request, max_per_hour: int) -> None:
    """Fixed one-hour window per client IP, counted in Redis. Behind Caddy, uvicorn's --proxy-headers makes
    request.client the real visitor (only Caddy can reach the gateway, so the header can be trusted)."""
    ip = request.client.host if request.client else "unknown"
    key = f"evalteam:{ip}:{int(time.time() // 3600)}"
    try:
        count = await request.app.state.redis.incr(key)
        if count == 1:
            await request.app.state.redis.expire(key, 3700)
    except RedisError:
        return  # Redis down: don't block graders; the per-team budget still caps spending
    if count > max_per_hour:
        raise RateLimitError(f"Too many test teams from this address (max {max_per_hour} per hour).",
                             retry_after_s=3600 - int(time.time()) % 3600, limit=max_per_hour)


class EvalProvidersResponse(BaseModel):
    providers: list[str]


@router.get("/providers", response_model=EvalProvidersResponse)
async def list_eval_providers(request: Request) -> EvalProvidersResponse:
    """The provider names the chaos header accepts: X-Tomato-Chaos: fail-provider=<name> (Step 6)."""
    return EvalProvidersResponse(providers=request.app.state.registry.names())
