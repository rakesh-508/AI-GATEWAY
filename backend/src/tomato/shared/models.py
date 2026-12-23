"""Database tables for the control plane: teams and their API keys.

Later steps add more tables (prompts, traces, cache entries) in this module or next to it.
"""

import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import Boolean, DateTime, Float, ForeignKey, Integer, Numeric, String, Text, UniqueConstraint, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from tomato.shared.db import Base

DEFAULT_RPM = 60
DEFAULT_ROUTING_POLICY = "cheapest"
DEFAULT_CACHE_THRESHOLD = 0.95  # measured on Gemini SEMANTIC_SIMILARITY embeddings, see docs/steps/10-semantic-cache.md
DEFAULT_CACHE_TTL_S = 3600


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

    # Semantic cache settings (Step 10): on/off, how similar a question must be, how long answers live.
    cache_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    cache_threshold: Mapped[float] = mapped_column(Float, default=DEFAULT_CACHE_THRESHOLD)
    cache_ttl_s: Mapped[int] = mapped_column(Integer, default=DEFAULT_CACHE_TTL_S)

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


class Trace(Base):
    """One row per gateway request (Step 9). Written by the trace worker, never by the gateway itself.

    No foreign key to teams: traces are history. They must survive a team being deleted,
    and writing them must never fail because of a missing team row. team_name is copied for the same reason.
    """

    __tablename__ = "traces"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)  # = the request id (X-Request-Id)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    team_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    team_name: Mapped[str | None] = mapped_column(String(100), nullable=True)
    api_key_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    endpoint: Mapped[str] = mapped_column(String(100))
    requested_model: Mapped[str | None] = mapped_column(String(100), nullable=True)
    policy: Mapped[str | None] = mapped_column(String(20), nullable=True)
    routed: Mapped[bool] = mapped_column(Boolean, default=False)
    model: Mapped[str | None] = mapped_column(String(100), nullable=True)
    provider: Mapped[str | None] = mapped_column(String(50), nullable=True)
    stream: Mapped[bool] = mapped_column(Boolean, default=False)
    status_code: Mapped[int] = mapped_column(Integer)
    error_code: Mapped[str | None] = mapped_column(String(50), nullable=True)
    error_message: Mapped[str | None] = mapped_column(String(600), nullable=True)
    prompt_tokens: Mapped[int] = mapped_column(Integer, default=0)
    completion_tokens: Mapped[int] = mapped_column(Integer, default=0)
    total_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cost_inr: Mapped[Decimal] = mapped_column(Numeric(14, 6), default=0)
    latency_ms: Mapped[float] = mapped_column(Float)
    provider_ms: Mapped[float | None] = mapped_column(Float, nullable=True)
    overhead_ms: Mapped[float | None] = mapped_column(Float, nullable=True)
    first_chunk_ms: Mapped[float | None] = mapped_column(Float, nullable=True)
    cache_hit: Mapped[bool] = mapped_column(Boolean, default=False)
    fallback: Mapped[bool] = mapped_column(Boolean, default=False)
    attempts: Mapped[list] = mapped_column(JSONB, default=list)
    pii_redacted: Mapped[dict] = mapped_column(JSONB, default=dict)
    schema_status: Mapped[str | None] = mapped_column(String(20), nullable=True)
    prompt_name: Mapped[str | None] = mapped_column(String(100), nullable=True)  # Step 11
    prompt_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    input_preview: Mapped[str | None] = mapped_column(String(600), nullable=True)
    output_preview: Mapped[str | None] = mapped_column(String(600), nullable=True)


class Prompt(Base):
    """A named prompt owned by one team, e.g. "refund-decision". Its text lives in PromptVersion rows.

    live_version is the POINTER: which version the gateway uses when an app doesn't ask for one.
    Promoting = moving this pointer. No code deploy.
    """

    __tablename__ = "prompts"
    __table_args__ = (UniqueConstraint("team_id", "name"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    team_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("teams.id", ondelete="CASCADE"))
    name: Mapped[str] = mapped_column(String(100))
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    live_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    versions: Mapped[list["PromptVersion"]] = relationship(
        back_populates="prompt", cascade="all, delete-orphan", order_by="PromptVersion.version")


class PromptVersion(Base):
    """One version of a prompt. IMMUTABLE: a change is a new version, so old results stay explainable
    ("v2 scored 82% last week" still means the exact v2 text) and versions can be cached forever."""

    __tablename__ = "prompt_versions"
    __table_args__ = (UniqueConstraint("prompt_id", "version"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    prompt_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("prompts.id", ondelete="CASCADE"))
    version: Mapped[int] = mapped_column(Integer)
    messages: Mapped[list] = mapped_column(JSONB)       # [{"role": "system", "content": "... {{order_id}} ..."}]
    variables: Mapped[list] = mapped_column(JSONB)      # ["order_id", ...] found in the messages
    params: Mapped[dict] = mapped_column(JSONB, default=dict)  # defaults: temperature, max_tokens, response_format
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    prompt: Mapped[Prompt] = relationship(back_populates="versions")


class PromptPromotion(Base):
    """History of every promotion and rollback: who's live, since when, and why (an audit trail)."""

    __tablename__ = "prompt_promotions"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    prompt_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("prompts.id", ondelete="CASCADE"))
    from_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    to_version: Mapped[int] = mapped_column(Integer)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
