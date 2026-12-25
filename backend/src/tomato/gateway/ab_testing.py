"""A/B routing (bonus): send a share of a team's traffic to a variant model and measure it on real users.

    team "support": experiment "cheaper-model", control gemini/flash-lite, variant groq/gpt-oss-20b, 20%
    request with "model": "auto"  →  80% control, 20% variant  (X-Tomato-AB: cheaper-model:variant)

Which requests take part: only those where the GATEWAY chooses the model ("auto" or an unknown name).
An app that names a model explicitly gets that model: an experiment must never override a deliberate choice.

Sticky assignment: with a unit id (X-Tomato-Session, or OpenAI's `user` field) the arm comes from a hash of
(experiment id, unit), so one user's conversation stays on one model and the next request agrees with the
last. Without one, each request is assigned at random. The hash includes the experiment id, so a new
experiment reshuffles users instead of reusing the old split.

The arm's model goes FIRST in the candidate list; fallback still works (if it fails, the policy's next
model answers, and the trace shows it). Results come from the traces, see ab_testing_report.py.

Where the experiment comes from: it rides along in AuthContext, cached with the key. Creating or stopping
an experiment bumps the auth version, so the next request sees the change. No extra lookup per request.
"""

import hashlib
import random
import uuid
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tomato.shared.models import ABTest

CONTROL, VARIANT = "control", "variant"


@dataclass(frozen=True)
class Experiment:
    id: uuid.UUID
    name: str
    control_model: str
    variant_model: str
    variant_percent: int  # 1–99

    def arm_for(self, unit: str | None) -> str:
        bucket = (int(hashlib.sha256(f"{self.id}:{unit}".encode()).hexdigest()[:8], 16) % 100
                  if unit else random.randrange(100))
        return VARIANT if bucket < self.variant_percent else CONTROL

    def model_for(self, arm: str) -> str:
        return self.variant_model if arm == VARIANT else self.control_model


async def running_experiment(session: AsyncSession, team_id: uuid.UUID) -> Experiment | None:
    row = (await session.execute(
        select(ABTest).where(ABTest.team_id == team_id, ABTest.status == "running"))).scalar_one_or_none()
    if row is None:
        return None
    return Experiment(row.id, row.name, row.control_model, row.variant_model, row.variant_percent)
