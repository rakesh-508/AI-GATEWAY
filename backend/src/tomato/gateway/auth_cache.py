"""Auth cache: key hash → AuthContext, in the gateway's memory.

Without it, EVERY request runs a Postgres query to find its key and team (found by the Step 16 load
test: with 50 concurrent streams the DB pool churned and auth cost hundreds of ms). With it:

    request → GET auth:version from Redis (~0.2 ms, Redis is already on the hot path for rate limits)
            → cached entry with the SAME version and not older than TTL?  → use it (no DB)
            → otherwise → Postgres lookup → cache it with the current version

Correctness: the control plane bumps auth:version on every team/key change, so a revoked key or a
new budget is seen on the next request, exactly as before. The TTL (60 s) is only a safety net in case
a bump is ever missed. If Redis is down we simply go to Postgres every time (slower, still correct).

Only VALID keys are cached: random wrong keys can't fill the memory. Max 10,000 entries.
"""

import time

from redis.asyncio import Redis
from redis.exceptions import RedisError

from tomato.gateway.auth import AuthContext
from tomato.shared.auth_version import AUTH_VERSION_KEY

TTL_S = 60.0
MAX_ENTRIES = 10_000


class AuthCache:
    def __init__(self, redis: Redis, ttl_s: float = TTL_S, max_entries: int = MAX_ENTRIES):
        self._redis = redis
        self._ttl_s = ttl_s
        self._max = max_entries
        self._entries: dict[str, tuple[AuthContext, int, float]] = {}  # key_hash → (auth, version, stored_at)
        self.hits = self.misses = 0

    async def version(self) -> int | None:
        """The current auth version, or None if Redis can't tell us (then: don't trust the cache)."""
        try:
            return int(await self._redis.get(AUTH_VERSION_KEY) or 0)
        except (RedisError, ValueError):
            return None

    def get(self, key_hash: str, version: int | None) -> AuthContext | None:
        entry = self._entries.get(key_hash)
        if entry is None or version is None:
            self.misses += 1
            return None
        auth, stored_version, stored_at = entry
        if stored_version != version or time.monotonic() - stored_at > self._ttl_s:
            del self._entries[key_hash]
            self.misses += 1
            return None
        self.hits += 1
        return auth

    def put(self, key_hash: str, auth: AuthContext, version: int | None) -> None:
        if version is None:
            return
        if len(self._entries) >= self._max:
            self._entries.clear()  # simple and safe: everything is re-read from Postgres once
        self._entries[key_hash] = (auth, version, time.monotonic())

    def stats(self) -> dict:
        return {"entries": len(self._entries), "hits": self.hits, "misses": self.misses}
