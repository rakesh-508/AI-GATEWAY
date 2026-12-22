"""Repositories: the only code that talks to the database tables.

Pattern: Repository.
The rest of the app asks for data ("find the key with this hash") and doesn't know about SQL.

SOLID:
- D (dependency inversion): services depend on the small Protocol interfaces below, not on
  SQLAlchemy. Tests or later steps can swap in another implementation (for example, a cached one).
- I (interface segregation): each interface has only the methods its users need.
"""

from typing import Protocol

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tomato.shared.models import ApiKey, Team


class TeamRepository(Protocol):
    async def add(self, team: Team) -> Team: ...


class ApiKeyRepository(Protocol):
    async def add(self, api_key: ApiKey) -> ApiKey: ...
    async def find_active_by_hash(self, key_hash: str) -> ApiKey | None: ...


class SqlTeamRepository:
    def __init__(self, session: AsyncSession):
        self._session = session

    async def add(self, team: Team) -> Team:
        self._session.add(team)
        await self._session.flush()  # sends the INSERT now, so team.id is ready; the commit comes later
        return team


class SqlApiKeyRepository:
    def __init__(self, session: AsyncSession):
        self._session = session

    async def add(self, api_key: ApiKey) -> ApiKey:
        self._session.add(api_key)
        await self._session.flush()
        return api_key

    async def find_active_by_hash(self, key_hash: str) -> ApiKey | None:
        query = select(ApiKey).where(ApiKey.key_hash == key_hash, ApiKey.is_active.is_(True))
        return (await self._session.execute(query)).scalar_one_or_none()
