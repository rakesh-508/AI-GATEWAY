"""Per-team budgets in ₹ and tokens, reset every calendar month.

Two moments:
    BEFORE a call: BudgetCheck asks "spent this month ≥ budget?" → 429 budget_exceeded, provider never called.
    AFTER a call:  UsageMeter.charge() adds the cost of the model that REALLY answered (the fallback model, if any).

Storage: one Redis hash per team per month:
    budget:{team_id}:{YYYY-MM}  →  { inr_micro: <int>, tokens: <int> }
- inr_micro = rupees × 1,000,000 as a whole number. HINCRBY on whole numbers is exact; adding
  fractions like 0.000308 again and again would collect rounding errors.
- A new month is a new key, so budgets reset automatically. Old keys expire after ~40 days.

Tokens come straight from the provider's own `usage` numbers, so our accounting matches their bill.

Known limit: requests that are already running when the budget runs out can still finish, so a team can
overspend by the cost of its in-flight requests. Reserving an estimated cost up front would close that gap.
"""

import logging
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from redis.asyncio import Redis
from redis.exceptions import RedisError

from tomato.shared.errors import BudgetExceededError

log = logging.getLogger(__name__)

IST = timezone(timedelta(hours=5, minutes=30))  # Tomato is an Indian company: months follow IST
MICRO = Decimal(1_000_000)
KEY_TTL_S = 40 * 24 * 3600


def current_period() -> str:
    return datetime.now(IST).strftime("%Y-%m")


class UsageMeter:
    """Reads and adds to each team's spending for the current month."""

    def __init__(self, redis: Redis):
        self._redis = redis

    @staticmethod
    def _key(team_id: uuid.UUID) -> str:
        return f"budget:{team_id}:{current_period()}"

    async def spent(self, team_id: uuid.UUID) -> tuple[Decimal, int]:
        """(₹ spent, tokens used) this month."""
        return self.parse_spent(await self._redis.hmget(self._key(team_id), "inr_micro", "tokens"))

    def queue_spent(self, pipe, team_id: uuid.UUID) -> None:
        """Same read, added to a shared pipeline (LimitsCheck); parse the answer with parse_spent()."""
        pipe.hmget(self._key(team_id), "inr_micro", "tokens")

    @staticmethod
    def parse_spent(values) -> tuple[Decimal, int]:
        inr_micro, tokens = (int(v or 0) for v in values)
        return Decimal(inr_micro) / MICRO, tokens

    async def charge(self, team_id: uuid.UUID, cost_inr: Decimal, tokens: int) -> None:
        key = self._key(team_id)
        try:
            async with self._redis.pipeline(transaction=True) as pipe:
                pipe.hincrby(key, "inr_micro", int((cost_inr * MICRO).to_integral_value()))
                pipe.hincrby(key, "tokens", tokens)
                pipe.expire(key, KEY_TTL_S)
                await pipe.execute()
        except RedisError:
            # The answer was already delivered, so we can't undo it. Log it; Step 9's traces keep the
            # cost of every request in Postgres, so the total can be rebuilt from there.
            log.error("Could not record usage for team %s (₹%s, %s tokens)", team_id, cost_inr, tokens, exc_info=True)


def has_budget(auth) -> bool:
    return auth.budget_inr is not None or auth.token_budget is not None


def enforce_budget(auth, spent_inr: Decimal, spent_tokens: int) -> None:
    """Stop the request (429 budget_exceeded) if the team has used up its ₹ or token budget this month.
    Called by LimitsCheck (gateway/limits/checks.py) before the provider is called."""
    if auth.budget_inr is not None and spent_inr >= auth.budget_inr:
        raise BudgetExceededError(
            f"Monthly budget of ₹{auth.budget_inr} reached for team '{auth.team_name}' "
            f"(spent ₹{spent_inr:.4f}). Ask an admin to raise it."
        )
    if auth.token_budget is not None and spent_tokens >= auth.token_budget:
        raise BudgetExceededError(
            f"Monthly token budget of {auth.token_budget} reached for team '{auth.team_name}' "
            f"(used {spent_tokens})."
        )
