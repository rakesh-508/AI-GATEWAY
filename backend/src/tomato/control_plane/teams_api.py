"""Teams, API keys, budgets and policies (admin).

    GET   /api/teams                 all teams + active key count + this month's spend vs budget
    POST  /api/teams                 create a team AND its first key (plain key shown once)
    GET   /api/teams/{id}            one team, its keys (prefix only) and usage
    PATCH /api/teams/{id}            budgets, blocked topics, routing policy, cache settings
    POST  /api/teams/{id}/keys       another key for the team (plain key shown once)
    PATCH /api/keys/{id}             change a key's RPM limit, rename, revoke (is_active=false) / re-enable
    GET   /api/meta                  what the UI's dropdowns offer: routing policies and the model catalog

Every change takes effect on the gateway's next request (it reads teams and keys per request).
"""

import uuid
from decimal import Decimal
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field

from tomato.control_plane.deps import AdminDep, RoleDep, SessionDep
from tomato.control_plane.team_admin import NewKey, TeamAdmin
from tomato.gateway.catalog import DEFAULT_MODELS
from tomato.gateway.routing.policies import DEFAULT_POLICY, POLICY_NAMES
from tomato.shared.models import ApiKey, Team

router = APIRouter(prefix="/api", tags=["teams & keys"], dependencies=[AdminDep])


def get_admin(request: Request, session: SessionDep) -> TeamAdmin:
    return TeamAdmin(session, request.app.state.redis)


AdminService = Annotated[TeamAdmin, Depends(get_admin)]


class TeamSettings(BaseModel):
    """Fields an admin may set. All optional on PATCH: only the ones sent are changed (null = no limit)."""
    budget_inr: Decimal | None = Field(default=None, ge=0, examples=[500])
    token_budget: int | None = Field(default=None, ge=0)
    blocked_topics: list[str] | None = Field(default=None, examples=[["cricket", "politics"]])
    routing_policy: str | None = Field(default=None, examples=["cheapest"])
    cache_enabled: bool | None = None
    cache_threshold: float | None = Field(default=None, ge=0.5, le=1.0)
    cache_ttl_s: int | None = Field(default=None, ge=0, le=30 * 24 * 3600)


class CreateTeam(TeamSettings):
    name: str = Field(min_length=1, max_length=100, examples=["food-delivery"])
    key_name: str = Field(default="default", max_length=100)
    rpm_limit: int | None = Field(default=None, gt=0, le=100_000)


class CreateKey(BaseModel):
    name: str = Field(default="default", min_length=1, max_length=100, examples=["refund-bot"])
    rpm_limit: int | None = Field(default=None, gt=0, le=100_000)


class UpdateKey(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    rpm_limit: int | None = Field(default=None, gt=0, le=100_000)
    is_active: bool | None = None


def key_out(k: ApiKey) -> dict[str, Any]:
    return {"id": str(k.id), "team_id": str(k.team_id), "name": k.name, "prefix": k.key_prefix,
            "rpm_limit": k.rpm_limit, "is_active": k.is_active, "created_at": k.created_at}


def new_key_out(n: NewKey) -> dict[str, Any]:
    return {**key_out(n.key), "api_key": n.plain,
            "note": "Copy this key now. It is stored only as a hash and can't be shown again."}


def team_out(t: Team) -> dict[str, Any]:
    return {"id": str(t.id), "name": t.name,
            "budget_inr": float(t.budget_inr) if t.budget_inr is not None else None,
            "token_budget": t.token_budget, "blocked_topics": t.blocked_topics or [],
            "routing_policy": t.routing_policy, "cache_enabled": t.cache_enabled,
            "cache_threshold": t.cache_threshold, "cache_ttl_s": t.cache_ttl_s, "created_at": t.created_at}


@router.get("/meta")
async def meta(role: RoleDep) -> dict:
    return {"role": role, "routing_policies": list(POLICY_NAMES), "default_policy": DEFAULT_POLICY,
            "models": [{"name": m.name, "provider": m.provider, "quality": m.quality,
                        "input_usd_per_1m": float(m.input_usd_per_1m), "output_usd_per_1m": float(m.output_usd_per_1m)}
                       for m in DEFAULT_MODELS]}


@router.get("/teams")
async def list_teams(admin: AdminService) -> dict:
    teams, counts = await admin.list_teams(), await admin.key_counts()
    return {"data": [{**team_out(t), "active_keys": counts.get(t.id, 0), "usage": await admin.usage(t)} for t in teams]}


@router.post("/teams", status_code=201)
async def create_team(body: CreateTeam, admin: AdminService) -> dict:
    settings = body.model_dump(exclude_unset=True, exclude={"name", "key_name", "rpm_limit"})
    team, new_key = await admin.create_team(body.name, key_name=body.key_name, rpm_limit=body.rpm_limit, **settings)
    return {**team_out(team), "key": new_key_out(new_key)}


@router.get("/teams/{team_id}")
async def get_team(team_id: uuid.UUID, admin: AdminService) -> dict:
    team = await admin.get_team(team_id)
    return {**team_out(team), "keys": [key_out(k) for k in await admin.list_keys(team_id)],
            "usage": await admin.usage(team)}


@router.patch("/teams/{team_id}")
async def update_team(team_id: uuid.UUID, body: TeamSettings, admin: AdminService) -> dict:
    return team_out(await admin.update_team(team_id, body.model_dump(exclude_unset=True)))


@router.post("/teams/{team_id}/keys", status_code=201)
async def create_key(team_id: uuid.UUID, body: CreateKey, admin: AdminService) -> dict:
    return new_key_out(await admin.create_key(team_id, body.name, body.rpm_limit))


@router.patch("/keys/{key_id}")
async def update_key(key_id: uuid.UUID, body: UpdateKey, admin: AdminService) -> dict:
    return key_out(await admin.update_key(key_id, **body.model_dump(exclude_unset=True)))
