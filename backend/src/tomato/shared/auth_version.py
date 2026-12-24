"""The "auth version": one Redis counter that says "some team or key changed".

The gateway caches who-owns-which-key in memory (gateway/auth_cache.py). Anything that changes a
team or a key (control plane edits, an eval run revoking its temporary key) calls bump(). The gateway
compares the number on every request, so a cached entry is never used after a change: edits still
apply on the very next request. One Redis GET replaces one Postgres query per request.
"""

import logging

from redis.asyncio import Redis
from redis.exceptions import RedisError

log = logging.getLogger(__name__)

AUTH_VERSION_KEY = "auth:version"


async def bump(redis: Redis | None) -> None:
    if redis is None:
        return
    try:
        await redis.incr(AUTH_VERSION_KEY)
    except RedisError:
        # The gateway's cache entries also expire after a short TTL, so a missed bump heals itself.
        log.warning("Could not bump %s; gateway auth caches will refresh on their TTL", AUTH_VERSION_KEY)
