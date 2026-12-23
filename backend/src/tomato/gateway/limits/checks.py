"""Pre-call checks: run in order BEFORE any provider is called. Any check can stop the request.

Pattern: Chain of Responsibility. ChatService holds a list of checks:
    [RateLimitCheck, BudgetCheck (next piece), guardrails (Step 8), ...]
and runs each one. The first check that says no raises a GatewayError and the request stops there.
That's cheap: no provider was called, no tokens spent.

SOLID: O (a new check is a new class added to the list; ChatService doesn't change),
       S (each check does one thing), D (ChatService depends on the PreCallCheck interface).
"""

import logging
from typing import Protocol

from redis.exceptions import RedisError

from tomato.gateway.context import RequestContext
from tomato.gateway.limits.rate_limiter import RateLimiter
from tomato.gateway.schemas import ChatCompletionRequest
from tomato.shared.errors import RateLimitError

log = logging.getLogger(__name__)


class PreCallCheck(Protocol):
    async def check(self, request: ChatCompletionRequest, ctx: RequestContext) -> None:
        """Return normally to let the request continue; raise a GatewayError to stop it.
        A check may also change the request (e.g. PII redaction) or note facts on ctx."""


class RateLimitCheck:
    def __init__(self, limiter: RateLimiter):
        self._limiter = limiter

    async def check(self, request: ChatCompletionRequest, ctx: RequestContext) -> None:
        auth = ctx.auth
        try:
            decision = await self._limiter.check(str(auth.api_key_id), auth.rpm_limit)
        except RedisError:
            # Fail OPEN: if Redis is down, let traffic through rather than take every team offline.
            # Trade-off: limits are briefly not enforced; providers' own limits and budgets still apply.
            log.warning("Rate limiter unavailable (Redis error); allowing request", exc_info=True)
            return
        if not decision.allowed:
            raise RateLimitError(
                f"Rate limit of {decision.limit} requests per minute exceeded for this key. "
                f"Retry in {decision.retry_after_s} s.",
                retry_after_s=decision.retry_after_s,
                limit=decision.limit,
            )
