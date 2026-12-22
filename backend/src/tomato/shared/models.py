"""Database tables for the control plane: teams and their API keys.

Later steps add more tables (prompts, traces, cache entries) in this module or next to it.
"""

import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, Numeric, String, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from tomato.shared.db import Base

DEFAULT_RPM = 60
DEFAULT_ROUTING_POLICY = "cheapest"


class Team(Base):
    """A product team that calls LLMs through the gateway. Budgets and policies are per team."""

    __tablename__ = "teams"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(100), unique=True)

    # Money is stored as an exact decimal, never a float: 0.1 + 0.2 != 0.3 in floating point.
    # NULL means "no limit".
    budget_inr: Mapped[Decimal | None] = mapped_column(Numeric(12, 4), nullable=True)
    token_budget: Mapped[int | None] = mapped_column(Integer, nullable=True)

    # Topics this team's users may not ask about (checked by guardrails in Step 8).
    blocked_topics: Mapped[list[str]] = mapped_column(JSONB, default=list)

    # Which routing policy to use when the request says model="auto" (Step 5).
    routing_policy: Mapped[str] = mapped_column(String(20), default=DEFAULT_ROUTING_POLICY)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    api_keys: Mapped[list["ApiKey"]] = relationship(back_populates="team", cascade="all, delete-orphan")


class ApiKey(Base):
    """A key a team uses to call the gateway. A team can have several (one per app, for example).

    We never store the key itself, only its SHA-256 hash (see security.py).
    The rate limit lives here, not on the team: the brief asks for "per-key requests per minute".
    """

    __tablename__ = "api_keys"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    team_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("teams.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(100), default="default")

    key_prefix: Mapped[str] = mapped_column(String(16))  # first characters, safe to show in the admin UI
    key_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)

    rpm_limit: Mapped[int] = mapped_column(Integer, default=DEFAULT_RPM)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    # lazy="joined": loading a key also loads its team in the same query (one round trip, not two).
    team: Mapped[Team] = relationship(back_populates="api_keys", lazy="joined")
