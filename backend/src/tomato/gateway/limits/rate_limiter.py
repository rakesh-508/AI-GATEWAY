"""Per-key rate limit: at most N requests in any 60-second window (sliding window log, in Redis).

For each key, Redis keeps a sorted set of the times of its recent requests:
    ratelimit:{key_id}  →  { request_id: timestamp_ms, ... }

On each request, ONE Lua script (Redis runs it as a single, uninterruptible step):
    1. forget entries older than 60 s
    2. count what's left
    3. under the limit → add this request, allow
       at the limit    → reject, and say when the oldest entry expires (Retry-After)

Why a sliding window and not "count per clock minute"? A fixed minute lets an app send N requests at
10:00:59 and N more at 10:01:00, which is 2N in two seconds. A sliding window always looks at the last 60 s.

Why one Lua script? If "count" and "add" were separate commands, two requests arriving together could
both read "N-1" and both get in. The script makes check-and-add atomic.

Why Redis? It runs on every request (sub-millisecond), and several gateway processes share one count.
"""

import time
import uuid
from dataclasses import dataclass

from redis.asyncio import Redis

WINDOW_MS = 60_000

_SLIDING_WINDOW = """
local key      = KEYS[1]
local now      = tonumber(ARGV[1])
local window   = tonumber(ARGV[2])
local limit    = tonumber(ARGV[3])
local member   = ARGV[4]

redis.call('ZREMRANGEBYSCORE', key, 0, now - window)
local count = redis.call('ZCARD', key)
if count < limit then
    redis.call('ZADD', key, now, member)
    redis.call('PEXPIRE', key, window)
    return {1, limit - count - 1, 0}
end
local oldest = redis.call('ZRANGE', key, 0, 0, 'WITHSCORES')
local retry_ms = window - (now - tonumber(oldest[2]))
return {0, 0, retry_ms}
"""


@dataclass(frozen=True)
class RateLimitDecision:
    allowed: bool
    limit: int
    remaining: int
    retry_after_s: int  # 0 when allowed


class RateLimiter:
    def __init__(self, redis: Redis):
        self._redis = redis
        self._script = redis.register_script(_SLIDING_WINDOW)

    async def check(self, key_id: str, limit_per_minute: int) -> RateLimitDecision:
        now_ms = int(time.time() * 1000)
        result = await self._script(
            keys=[f"ratelimit:{key_id}"],
            args=[now_ms, WINDOW_MS, limit_per_minute, uuid.uuid4().hex],
        )
        return self.decision(result, limit_per_minute)

    @staticmethod
    def queue(pipe, key_id: str, limit_per_minute: int) -> None:
        """Add this check to a shared Redis pipeline (LimitsCheck), to be answered in the same round trip.

        EVAL, not EVALSHA: redis-py checks a pipeline's registered scripts with an extra SCRIPT EXISTS
        round trip on every execute, which is the very thing the pipeline is meant to save. Redis caches
        the compiled script by its hash, so sending the ~500-byte text each time costs next to nothing."""
        pipe.eval(_SLIDING_WINDOW, 1, f"ratelimit:{key_id}",
                  int(time.time() * 1000), WINDOW_MS, limit_per_minute, uuid.uuid4().hex)

    @staticmethod
    def decision(result, limit_per_minute: int) -> RateLimitDecision:
        allowed, remaining, retry_ms = result
        retry_after_s = max(1, -(-int(retry_ms) // 1000)) if not allowed else 0  # round up to whole seconds
        return RateLimitDecision(bool(allowed), limit_per_minute, int(remaining), retry_after_s)
