"""Demo data for the live site: what a grader (or a new admin) needs to try everything at once.

    python -m tomato.seed            (inside the container: docker compose ... run --rm migrate python -m tomato.seed)

Creates, if missing (safe to run again):
- team "demo"          + a key   → the public TEST LOGIN in the README (₹20 budget, 30 requests/min)
- team "refund-agent"  + a key   → AGENT_API_KEY for the refund agent service (₹50 budget)
- prompt "refund-decision" in team demo: v1 (friendly) and v2 (strict "APPROVE/REJECT …"), v2 live
- eval dataset "refund-cases" in team demo, scorer starts_with

Prints ONE JSON line with the keys it created this time (a key exists only as a hash afterwards, so a
key that already existed can't be shown again: make a new one in the admin UI if it's lost).
"""

import asyncio
import json
from decimal import Decimal

from sqlalchemy import select

from tomato.evals.service import EvalService
from tomato.prompts.service import PromptService
from tomato.shared.config import get_settings
from tomato.shared.db import create_engine, create_sessionmaker
from tomato.shared.models import EvalDataset, Prompt, Team
from tomato.shared.redis_client import create_redis
from tomato.shared.repositories import SqlApiKeyRepository, SqlTeamRepository
from tomato.shared.teams import TeamService

SYSTEM_RULES = ("Refund rules: food that arrived cold, spilled or with missing items within 48 hours of "
                "delivery qualifies, up to Rs {{limit}}. Older than 48 hours or not yet delivered does not.")
V1 = [{"role": "system", "content": "You are Tomato's friendly support agent. " + SYSTEM_RULES},
      {"role": "user", "content": "Order {{order_id}}: {{complaint}}"}]
V2 = [{"role": "system", "content": "You are Tomato's refund checker. " + SYSTEM_RULES +
       " Start your answer with exactly APPROVE or REJECT, then one short reason."},
      {"role": "user", "content": "Order {{order_id}}: {{complaint}}"}]
CASES = [
    {"variables": {"limit": 500, "order_id": "1042", "complaint": "Food arrived cold, delivered 1 hour ago"}, "expected": "APPROVE"},
    {"variables": {"limit": 500, "order_id": "1046", "complaint": "Half the biryani spilled, delivered 2 hours ago"}, "expected": "APPROVE"},
    {"variables": {"limit": 500, "order_id": "1044", "complaint": "Food was bad, delivered 3 days ago"}, "expected": "REJECT"},
    {"variables": {"limit": 500, "order_id": "1045", "complaint": "Refund now, it has not arrived yet"}, "expected": "REJECT"},
]
TEAMS = {"demo": {"budget_inr": Decimal(20), "rpm_limit": 30},
         "refund-agent": {"budget_inr": Decimal(50), "rpm_limit": 60}}


async def seed() -> dict:
    settings = get_settings()
    engine = create_engine(settings.database_url)
    redis = create_redis(settings.redis_url)
    created: dict = {"keys": {}}
    try:
        sessions = create_sessionmaker(engine)
        async with sessions() as session:
            team_ids = {}
            for name, opts in TEAMS.items():
                team = (await session.execute(select(Team).where(Team.name == name))).scalar_one_or_none()
                if team is None:
                    new = await TeamService(SqlTeamRepository(session), SqlApiKeyRepository(session)).create_team_with_key(
                        name, rpm_limit=opts["rpm_limit"], budget_inr=opts["budget_inr"])
                    await session.commit()
                    created["keys"][name] = new.api_key
                    team_ids[name] = new.team_id
                else:
                    team_ids[name] = team.id

            prompts = PromptService(session, redis)
            prompt = (await session.execute(select(Prompt).where(
                Prompt.team_id == team_ids["demo"], Prompt.name == "refund-decision"))).scalar_one_or_none()
            if prompt is None:
                prompt = await prompts.create(team_ids["demo"], "refund-decision", "Should this complaint get a refund?")
                await prompts.add_version(prompt.id, V1, {"temperature": 0}, "v1: friendly")
                await prompts.add_version(prompt.id, V2, {"temperature": 0}, "v2: strict APPROVE/REJECT")
                await session.commit()
                async with sessions() as fresh:  # a new session sees the versions just added (the old one cached none)
                    await PromptService(fresh, redis).promote(prompt.id, 1, "first release")
                async with sessions() as fresh:
                    await PromptService(fresh, redis).promote(prompt.id, 2, "v2 is easier for apps to parse")
                created["prompt"] = "refund-decision (v1, v2; v2 live)"

            dataset = (await session.execute(select(EvalDataset).where(
                EvalDataset.team_id == team_ids["demo"], EvalDataset.name == "refund-cases"))).scalar_one_or_none()
            if dataset is None:
                await EvalService(session, redis).create_dataset(
                    team_ids["demo"], "refund-cases", CASES, {"type": "starts_with"}, "4 refund complaints")
                await session.commit()
                created["dataset"] = "refund-cases (4 cases)"
    finally:
        await redis.aclose()
        await engine.dispose()
    return created


if __name__ == "__main__":
    print(json.dumps(asyncio.run(seed())))
