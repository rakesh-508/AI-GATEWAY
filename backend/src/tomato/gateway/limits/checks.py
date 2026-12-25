"""Pre-call checks: run in order BEFORE any provider is called. Any check can stop the request.

Pattern: Chain of Responsibility. ChatService holds a list of checks:
    [LimitsCheck (rate limit + budget), BlockedTopicCheck, PiiRedactionCheck]
and runs each one. The first check that says no raises a GatewayError and the request stops there.
That's cheap: no provider was called, no tokens spent.

SOLID: O (a new check is a new class added to the list; ChatService doesn't change),
       S (each check does one thing), D (ChatService depends on the PreCallCheck interface).
"""

import logging
from typing import Protocol

from redis.exceptions import RedisError

from tomato.gateway.context import RequestContext
from tomato.gateway.limits.budget import UsageMeter, enforce_budget, has_budget
from tomato.gateway.limits.rate_limiter import RateLimiter
from tomato.gateway.schemas import ChatCompletionRequest
from tomato.shared.errors import RateLimitError

log = logging.getLogger(__name__)


class PreCallCheck(Protocol):
    async def check(self, request: ChatCompletionRequest, ctx: RequestContext) -> None:
        """Return normally to let the request continue; raise a GatewayError to stop it.
        A check may also change the request (e.g. PII redaction) or note facts on ctx."""


class LimitsCheck:
    """Rate limit, then budget, decided from ONE Redis round trip.

    They used to be two checks with a round trip each. The G2 load test on the 2-vCPU server showed that
    each round trip before the provider call is also one more wait for the busy event loop, so they now
    share a pipeline: both questions go out together, both answers come back together.
    The decisions keep their order: a rate-limited request is refused as rate-limited, even if over budget too.
    """

    stage = "limits"

    def __init__(self, redis, limiter: RateLimiter, meter: UsageMeter):
        self._redis = redis
        self._limiter = limiter
        self._meter = meter

    async def check(self, request: ChatCompletionRequest, ctx: RequestContext) -> None:
        auth = ctx.auth
        budgeted = has_budget(auth)
        try:
            async with self._redis.pipeline(transaction=False) as pipe:
                self._limiter.queue(pipe, str(auth.api_key_id), auth.rpm_limit)
                if budgeted:
                    self._meter.queue_spent(pipe, auth.team_id)
                results = await pipe.execute()
        except RedisError:
            # Fail OPEN: if Redis is down, let traffic through rather than take every team offline.
            # Trade-off: limits are briefly not enforced; providers' own limits still apply.
            log.warning("Rate limit / budget store unavailable (Redis error); allowing request", exc_info=True)
            return

        decision = RateLimiter.decision(results[0], auth.rpm_limit)
        if not decision.allowed:
            raise RateLimitError(
                f"Rate limit of {decision.limit} requests per minute exceeded for this key. "
                f"Retry in {decision.retry_after_s} s.",
                retry_after_s=decision.retry_after_s,
                limit=decision.limit,
            )
        if budgeted:
            enforce_budget(auth, *UsageMeter.parse_spent(results[1]))
