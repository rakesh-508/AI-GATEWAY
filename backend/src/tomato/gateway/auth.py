"""Authentication: turn "Authorization: Bearer tmt_..." into "this request belongs to team X".

This is the first check on the hot path. Every later check needs to know the team:
rate limits (per key), budgets and guardrails (per team), routing policy (per team).
"""

import uuid
from dataclasses import dataclass, replace
from decimal import Decimal

from tomato.gateway.ab_testing import Experiment, running_experiment
from tomato.gateway.shadow_config import ShadowConfig, running_shadow
from tomato.shared.errors import AuthenticationError
from tomato.shared.repositories import ApiKeyRepository
from tomato.shared.security import hash_api_key


@dataclass(frozen=True)
class AuthContext:
    """Everything later steps need to know about the caller. Read-only (frozen)."""

    team_id: uuid.UUID
    team_name: str
    api_key_id: uuid.UUID
    rpm_limit: int
    budget_inr: Decimal | None
    token_budget: int | None
    blocked_topics: tuple[str, ...]
    routing_policy: str
    cache_enabled: bool = True
    cache_threshold: float = 0.95
    cache_ttl_s: int = 3600
    ab_test: Experiment | None = None  # Step 19: the team's running A/B experiment, if any
    shadow: ShadowConfig | None = None  # Step 20: the team's running shadow test, if any


class Authenticator:
    def __init__(self, keys: ApiKeyRepository):
        self._keys = keys

    async def authenticate(self, authorization_header: str | None) -> AuthContext:
        return await self.authenticate_hash(hash_api_key(self._extract_bearer_token(authorization_header)))

    async def authenticate_hash(self, key_hash: str) -> AuthContext:
        api_key = await self._keys.find_active_by_hash(key_hash)
        if api_key is None:
            # Same message for "unknown" and "deactivated": don't tell an attacker which keys exist.
            raise AuthenticationError("Invalid API key.")

        team = api_key.team
        return AuthContext(
            team_id=team.id,
            team_name=team.name,
            api_key_id=api_key.id,
            rpm_limit=api_key.rpm_limit,
            budget_inr=team.budget_inr,
            token_budget=team.token_budget,
            blocked_topics=tuple(team.blocked_topics or ()),
            routing_policy=team.routing_policy,
            cache_enabled=team.cache_enabled,
            cache_threshold=team.cache_threshold,
            cache_ttl_s=team.cache_ttl_s,
        )

    @staticmethod
    def _extract_bearer_token(header: str | None) -> str:
        if not header:
            raise AuthenticationError(
                "Missing API key. Send it as 'Authorization: Bearer <key>'.", code="missing_api_key"
            )
        scheme, _, token = header.partition(" ")
        if scheme.lower() != "bearer" or not token.strip():
            raise AuthenticationError(
                "Malformed Authorization header. Expected 'Bearer <key>'.", code="invalid_auth_header"
            )
        return token.strip()


class CachedAuthenticator:
    """Pattern: Decorator. Same job as Authenticator, but asks the in-memory AuthCache first and
    borrows a DB connection only on a miss (and gives it back at once)."""

    def __init__(self, sessionmaker, cache):
        self._sessionmaker = sessionmaker
        self._cache = cache

    async def authenticate(self, authorization_header: str | None) -> AuthContext:
        key_hash = hash_api_key(Authenticator._extract_bearer_token(authorization_header))
        version = await self._cache.version()  # read BEFORE the DB, so a change made meanwhile isn't hidden
        auth = self._cache.get(key_hash, version)
        if auth is None:
            from tomato.shared.repositories import SqlApiKeyRepository  # local import: no cycle at module load
            async with self._sessionmaker() as session:
                auth = await Authenticator(SqlApiKeyRepository(session)).authenticate_hash(key_hash)
                auth = replace(auth, ab_test=await running_experiment(session, auth.team_id),
                               shadow=await running_shadow(session, auth.team_id))
            self._cache.put(key_hash, auth, version)
        return auth
