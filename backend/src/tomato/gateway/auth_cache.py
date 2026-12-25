"""Auth cache: key hash → AuthContext, in the gateway's memory.

Without it, EVERY request runs a Postgres query to find its key and team (found by the Step 16 load
test: with 50 concurrent streams the DB pool churned and auth cost hundreds of ms). With it:

    request → current auth version (kept in memory by watch(), from Redis pub/sub; a Redis GET if not watching)
            → cached entry with the SAME version and not older than TTL?  → use it (no DB)
            → otherwise → Postgres lookup → cache it with the current version

Correctness: the control plane bumps auth:version on every team/key change, so a revoked key or a
new budget is seen on the next request, exactly as before. The TTL (60 s) is only a safety net in case
a bump is ever missed. If Redis is down we simply go to Postgres every time (slower, still correct).

Why pub/sub and not a GET per request? The G2 load test on the 2-vCPU server showed each Redis round trip
before the provider call costs a wait for the busy event loop, not just Redis' 0.2 ms. With watch() the
key check needs no round trip. Trade-off: a change is seen ~1 ms later (the time the message takes to
arrive) instead of instantly; a request already reading the old number had the same window before.

Only VALID keys are cached: random wrong keys can't fill the memory. Max 10,000 entries.
"""

import asyncio
import logging
import time

from redis.asyncio import Redis
from redis.exceptions import RedisError

from tomato.gateway.auth import AuthContext
from tomato.shared.auth_version import AUTH_VERSION_CHANNEL, AUTH_VERSION_KEY

log = logging.getLogger(__name__)

TTL_S = 60.0
MAX_ENTRIES = 10_000


class AuthCache:
    def __init__(self, redis: Redis, ttl_s: float = TTL_S, max_entries: int = MAX_ENTRIES):
        self._redis = redis
        self._ttl_s = ttl_s
        self._max = max_entries
        self._entries: dict[str, tuple[AuthContext, int, float]] = {}  # key_hash → (auth, version, stored_at)
        self._live_version: int | None = None  # set only while watch() is subscribed
        self.hits = self.misses = 0

    @property
    def watching(self) -> bool:
        return self._live_version is not None

    async def version(self) -> int | None:
        """The current auth version, or None if Redis can't tell us (then: don't trust the cache)."""
        if self._live_version is not None:
            return self._live_version  # no round trip: watch() keeps it fresh
        try:
            return int(await self._redis.get(AUTH_VERSION_KEY) or 0)
        except (RedisError, ValueError):
            return None

    async def watch(self, retry_s: float = 1.0) -> None:
        """Background task (one per gateway worker): keep the version in memory. Runs until cancelled.

        Subscribe FIRST, then read the current number: a bump that happens in between still arrives as a
        message, so none is missed. If the connection drops, fall back to a GET per request until resubscribed.
        """
        while True:
            pubsub = self._redis.pubsub(ignore_subscribe_messages=True)
            try:
                await pubsub.subscribe(AUTH_VERSION_CHANNEL)
                self._live_version = int(await self._redis.get(AUTH_VERSION_KEY) or 0)
                async for message in pubsub.listen():
                    if message["type"] == "message":
                        # max(): two admins bumping at once may publish out of order
                        self._live_version = max(self._live_version or 0, int(message["data"]))
            except asyncio.CancelledError:
                raise
            except (RedisError, OSError, ValueError):
                log.warning("Auth version watcher lost Redis; checking the version per request until it is back")
            finally:
                self._live_version = None
                try:
                    await pubsub.aclose()
                except Exception:  # noqa: BLE001 - best effort while the connection is already broken
                    pass
            await asyncio.sleep(retry_s)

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
        return {"entries": len(self._entries), "hits": self.hits, "misses": self.misses, "watching": self.watching}
