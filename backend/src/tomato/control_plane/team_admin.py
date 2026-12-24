"""Team admin: create and edit teams, their API keys, budgets and policies.

The gateway reads teams and keys from Postgres on every request (auth.py), so an edit here
takes effect on the NEXT request. No restart, no cache to clear.

Rules that live here (not in the HTTP layer):
- A plain API key is returned ONCE, at creation. We store only its hash, so nobody (not even
  an admin) can see it again. Lost key = make a new one, revoke the old.
- Revoking a key = is_active false. We never delete keys: traces still point at them.
- A routing policy must be one the gateway knows, so a typo can't break a team's "auto" traffic.
- "Spent this month" comes from the same Redis counters the BudgetCheck uses, so the UI shows
  exactly what the gateway enforces.
"""

import uuid
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from redis.asyncio import Redis
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from tomato.gateway.limits.budget import UsageMeter, current_period
from tomato.gateway.routing.policies import POLICY_NAMES
from tomato.shared.auth_version import bump as bump_auth_version
from tomato.shared.errors import ConflictError, InvalidRequestError, NotFoundError
from tomato.shared.models import DEFAULT_RPM, ApiKey, Team
from tomato.shared.security import display_prefix, generate_api_key, hash_api_key

EDITABLE = ("budget_inr", "token_budget", "blocked_topics", "routing_policy",
            "cache_enabled", "cache_threshold", "cache_ttl_s")


@dataclass(frozen=True)
class NewKey:
    key: ApiKey
    plain: str  # shown once


def clean_topics(topics: list[str]) -> list[str]:
    """Trim, lowercase, drop empties and duplicates; keep the order the admin typed."""
    seen: dict[str, None] = {}
    for t in topics:
        t = t.strip().lower()
        if t:
            seen.setdefault(t, None)
    return list(seen)


class TeamAdmin:
    def __init__(self, session: AsyncSession, redis: Redis):
        self._session = session
        self._redis = redis
        self._meter = UsageMeter(redis)

    # ---------------------------------------------------------------- teams
    async def create_team(self, name: str, *, key_name: str = "default", rpm_limit: int | None = None,
                          **settings: Any) -> tuple[Team, NewKey]:
        team = Team(name=name.strip(), blocked_topics=[])
        self._apply(team, settings)
        self._session.add(team)
        try:
            await self._session.flush()
        except IntegrityError:
            await self._session.rollback()
            raise ConflictError(f"A team named '{name}' already exists.") from None
        new_key = await self._add_key(team, key_name, rpm_limit)
        await self._session.commit()
        return team, new_key

    async def update_team(self, team_id: uuid.UUID, changes: dict[str, Any]) -> Team:
        team = await self.get_team(team_id)
        self._apply(team, changes)
        await self._session.commit()
        await bump_auth_version(self._redis)  # gateways drop their cached copy of this team
        return team

    async def get_team(self, team_id: uuid.UUID) -> Team:
        team = await self._session.get(Team, team_id)
        if team is None:
            raise NotFoundError(f"No team with id {team_id}.")
        return team

    async def list_teams(self) -> list[Team]:
        return list((await self._session.execute(select(Team).order_by(Team.created_at))).scalars())

    async def key_counts(self) -> dict[uuid.UUID, int]:
        rows = await self._session.execute(
            select(ApiKey.team_id, func.count()).where(ApiKey.is_active.is_(True)).group_by(ApiKey.team_id))
        return dict(rows.all())

    async def usage(self, team: Team) -> dict[str, Any]:
        """This month's spend vs. budget, from the gateway's own counters."""
        spent_inr, tokens = await self._meter.spent(team.id)
        budget = team.budget_inr
        return {"period": current_period(), "spent_inr": float(spent_inr), "tokens": tokens,
                "budget_inr": float(budget) if budget is not None else None,
                "token_budget": team.token_budget,
                "budget_used": float(spent_inr / budget) if budget else None}  # ₹0 budget: nothing to divide by

    # ---------------------------------------------------------------- keys
    async def create_key(self, team_id: uuid.UUID, name: str, rpm_limit: int | None) -> NewKey:
        team = await self.get_team(team_id)
        new_key = await self._add_key(team, name, rpm_limit)
        await self._session.commit()
        return new_key

    async def list_keys(self, team_id: uuid.UUID) -> list[ApiKey]:
        await self.get_team(team_id)
        query = select(ApiKey).where(ApiKey.team_id == team_id).order_by(ApiKey.created_at)
        return list((await self._session.execute(query)).scalars())

    async def update_key(self, key_id: uuid.UUID, *, rpm_limit: int | None = None,
                         is_active: bool | None = None, name: str | None = None) -> ApiKey:
        key = await self._session.get(ApiKey, key_id)
        if key is None:
            raise NotFoundError(f"No API key with id {key_id}.")
        if rpm_limit is not None:
            key.rpm_limit = rpm_limit
        if is_active is not None:
            key.is_active = is_active
        if name is not None:
            key.name = name
        await self._session.commit()
        await bump_auth_version(self._redis)  # e.g. a revoked key stops working on the next request
        return key

    # ---------------------------------------------------------------- helpers
    async def _add_key(self, team: Team, name: str, rpm_limit: int | None) -> NewKey:
        plain = generate_api_key()
        key = ApiKey(team_id=team.id, name=name or "default", key_prefix=display_prefix(plain),
                     key_hash=hash_api_key(plain), rpm_limit=rpm_limit or DEFAULT_RPM)
        self._session.add(key)
        await self._session.flush()
        return NewKey(key=key, plain=plain)

    @staticmethod
    def _apply(team: Team, changes: dict[str, Any]) -> None:
        for field, value in changes.items():
            if field not in EDITABLE:
                raise InvalidRequestError(f"'{field}' can't be changed here.")
            if field == "routing_policy" and value not in POLICY_NAMES:
                raise InvalidRequestError(f"Unknown routing policy '{value}'. Choose one of: {', '.join(POLICY_NAMES)}.",
                                          code="unknown_policy")
            if field == "blocked_topics":
                value = clean_topics(value or [])
            if field == "budget_inr" and value is not None:
                value = Decimal(str(value))
            setattr(team, field, value)
