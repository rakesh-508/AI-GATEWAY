"""Team service: the business rules for creating teams and their keys.

SOLID:
- S: this class decides *what* happens ("a new team gets one key").
  The repositories decide *how* it is stored. The API endpoints decide *how* it is exposed over HTTP.
- D: it receives its repositories from outside (constructor injection), so it can be
  used by the gateway's test hook today and by the control plane's admin API later.
"""

import uuid
from dataclasses import dataclass
from decimal import Decimal

from tomato.shared.models import DEFAULT_RPM, ApiKey, Team
from tomato.shared.repositories import ApiKeyRepository, TeamRepository
from tomato.shared.security import display_prefix, generate_api_key, hash_api_key


@dataclass(frozen=True)
class CreatedTeam:
    team_id: uuid.UUID
    api_key: str  # the plain key: shown once at creation, never stored or shown again


class TeamService:
    def __init__(self, teams: TeamRepository, keys: ApiKeyRepository):
        self._teams = teams
        self._keys = keys

    async def create_team_with_key(
        self,
        name: str,
        *,
        rpm_limit: int | None = None,
        budget_inr: Decimal | None = None,
        blocked_topics: list[str] | None = None,
    ) -> CreatedTeam:
        team = await self._teams.add(
            Team(name=name, budget_inr=budget_inr, blocked_topics=blocked_topics or [])
        )

        plain_key = generate_api_key()
        await self._keys.add(
            ApiKey(
                team_id=team.id,
                key_prefix=display_prefix(plain_key),
                key_hash=hash_api_key(plain_key),
                rpm_limit=rpm_limit or DEFAULT_RPM,
            )
        )
        return CreatedTeam(team_id=team.id, api_key=plain_key)
