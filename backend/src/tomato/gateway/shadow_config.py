"""The team's running shadow test (G3), as a small value carried in AuthContext.

Kept apart from shadow.py (the runner) so auth.py can import it without pulling in the whole gateway.
Starting or stopping a shadow test bumps the auth version, so the next request sees the change.
"""

import uuid
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tomato.shared.models import ShadowTest


@dataclass(frozen=True)
class ShadowConfig:
    id: uuid.UUID
    name: str
    candidate_model: str
    sample_percent: int  # 1–100


async def running_shadow(session: AsyncSession, team_id: uuid.UUID) -> ShadowConfig | None:
    row = (await session.execute(
        select(ShadowTest).where(ShadowTest.team_id == team_id, ShadowTest.status == "running"))).scalar_one_or_none()
    return ShadowConfig(row.id, row.name, row.candidate_model, row.sample_percent) if row else None
