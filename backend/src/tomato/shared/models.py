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
    session_id: Mapped[str | None] = mapped_column(String(64), nullable=True)  # Step 13: groups an agent's calls
    ab_test_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True, index=True)  # Step 19: which experiment
    ab_arm: Mapped[str | None] = mapped_column(String(10), nullable=True)            # control | variant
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


class EvalDataset(Base):
    """A set of test cases for one team: inputs (prompt variables) + what a correct answer looks like.

    scorer says how to grade an answer against `expected`, e.g. {"type": "contains"} (see evals/scoring.py).
    """

    __tablename__ = "eval_datasets"
    __table_args__ = (UniqueConstraint("team_id", "name"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    team_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("teams.id", ondelete="CASCADE"))
    name: Mapped[str] = mapped_column(String(100))
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    scorer: Mapped[dict] = mapped_column(JSONB, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    cases: Mapped[list["EvalCase"]] = relationship(
        back_populates="dataset", cascade="all, delete-orphan", order_by="EvalCase.position")


class EvalCase(Base):
    __tablename__ = "eval_cases"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    dataset_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("eval_datasets.id", ondelete="CASCADE"))
    position: Mapped[int] = mapped_column(Integer)
    variables: Mapped[dict] = mapped_column(JSONB)     # {"order_id": "1042", "complaint": "food arrived cold"}
    expected: Mapped[str] = mapped_column(Text)        # "APPROVE"

    dataset: Mapped[EvalDataset] = relationship(back_populates="cases")


class EvalRun(Base):
    """One comparison job: prompt versions × models × every case. A background worker executes it.

    status: queued → running → done | failed.   summary: the comparison table, filled at the end.
    """

    __tablename__ = "eval_runs"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    team_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("teams.id", ondelete="CASCADE"))
    prompt_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("prompts.id", ondelete="CASCADE"))
    dataset_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("eval_datasets.id", ondelete="CASCADE"))
    versions: Mapped[list] = mapped_column(JSONB)      # [1, 2]
    models: Mapped[list] = mapped_column(JSONB)        # ["groq/gpt-oss-20b", "gemini/flash-lite"]
    status: Mapped[str] = mapped_column(String(20), default="queued")
    api_key_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)  # the run's temporary key (revoked at the end)
    summary: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class EvalResult(Base):
    """One answer: one case × one prompt version × one model."""

    __tablename__ = "eval_results"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("eval_runs.id", ondelete="CASCADE"))
    case_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("eval_cases.id", ondelete="CASCADE"))
    version: Mapped[int] = mapped_column(Integer)
    model: Mapped[str] = mapped_column(String(100))
    output: Mapped[str | None] = mapped_column(Text, nullable=True)
    passed: Mapped[bool] = mapped_column(Boolean, default=False)
    latency_ms: Mapped[float | None] = mapped_column(Float, nullable=True)
    cost_inr: Mapped[Decimal] = mapped_column(Numeric(14, 6), default=0)
    total_tokens: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    request_id: Mapped[str | None] = mapped_column(String(64), nullable=True)  # → the trace of this call


class ABTest(Base):
    """Step 19: an A/B experiment. A share of a team's "auto" traffic goes to the variant model.

    At most one RUNNING experiment per team (a partial unique index). Stopping keeps the row and its traces,
    so the results stay readable.
    """

    __tablename__ = "ab_tests"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    team_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("teams.id", ondelete="CASCADE"))
    name: Mapped[str] = mapped_column(String(100))
    control_model: Mapped[str] = mapped_column(String(100))
    variant_model: Mapped[str] = mapped_column(String(100))
    variant_percent: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(20), default="running")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    stopped_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class TraceFeedback(Base):
    """Step 19: 👍/👎 from an app's user on one answer, by request id (the online quality signal)."""

    __tablename__ = "trace_feedback"

    request_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    team_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("teams.id", ondelete="CASCADE"))
    score: Mapped[int] = mapped_column(Integer)  # 1 or -1
    comment: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ShadowTest(Base):
    """G3: copy a sample of a team's real (non-stream) requests to a candidate model, in the background.

    The user only ever gets the production answer. The copy is never charged to the team's budget and never
    touches routing, breakers or the cache: it is measurement only. At most one RUNNING per team.
    """

    __tablename__ = "shadow_tests"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    team_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("teams.id", ondelete="CASCADE"))
    name: Mapped[str] = mapped_column(String(100))
    candidate_model: Mapped[str] = mapped_column(String(100))
    sample_percent: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(20), default="running")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    stopped_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ShadowResult(Base):
    """G3: one copied request: production's answer vs the candidate's, side by side."""

    __tablename__ = "shadow_results"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    shadow_test_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("shadow_tests.id", ondelete="CASCADE"))
    team_id: Mapped[uuid.UUID] = mapped_column()
    request_id: Mapped[uuid.UUID] = mapped_column()
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    primary_model: Mapped[str] = mapped_column(String(100))
    candidate_model: Mapped[str] = mapped_column(String(100))
    primary_latency_ms: Mapped[float | None] = mapped_column(Float, nullable=True)
    candidate_latency_ms: Mapped[float | None] = mapped_column(Float, nullable=True)
    primary_cost_inr: Mapped[Decimal] = mapped_column(Numeric(12, 6), default=Decimal(0))
    candidate_cost_inr: Mapped[Decimal] = mapped_column(Numeric(12, 6), default=Decimal(0))
    primary_tokens: Mapped[int] = mapped_column(Integer, default=0)
    candidate_tokens: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(20))  # ok | error
    error_code: Mapped[str | None] = mapped_column(String(50), nullable=True)
    exact_match: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    similarity: Mapped[float | None] = mapped_column(Float, nullable=True)
    text_similarity: Mapped[float | None] = mapped_column(Float, nullable=True)
    primary_preview: Mapped[str | None] = mapped_column(Text, nullable=True)
    candidate_preview: Mapped[str | None] = mapped_column(Text, nullable=True)
