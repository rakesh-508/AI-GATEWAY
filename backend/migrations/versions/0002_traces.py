"""Traces: one row per gateway request.

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-23
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "traces",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("team_id", sa.Uuid(), nullable=True),
        sa.Column("team_name", sa.String(100), nullable=True),
        sa.Column("api_key_id", sa.Uuid(), nullable=True),
        sa.Column("endpoint", sa.String(100), nullable=False),
        sa.Column("requested_model", sa.String(100), nullable=True),
        sa.Column("policy", sa.String(20), nullable=True),
        sa.Column("routed", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("model", sa.String(100), nullable=True),
        sa.Column("provider", sa.String(50), nullable=True),
        sa.Column("stream", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("status_code", sa.Integer(), nullable=False),
        sa.Column("error_code", sa.String(50), nullable=True),
        sa.Column("error_message", sa.String(600), nullable=True),
        sa.Column("prompt_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("completion_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("total_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("cost_inr", sa.Numeric(14, 6), nullable=False, server_default="0"),
        sa.Column("latency_ms", sa.Float(), nullable=False),
        sa.Column("provider_ms", sa.Float(), nullable=True),
        sa.Column("overhead_ms", sa.Float(), nullable=True),
        sa.Column("first_chunk_ms", sa.Float(), nullable=True),
        sa.Column("cache_hit", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("fallback", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("attempts", postgresql.JSONB(), nullable=False, server_default="[]"),
        sa.Column("pii_redacted", postgresql.JSONB(), nullable=False, server_default="{}"),
        sa.Column("schema_status", sa.String(20), nullable=True),
        sa.Column("input_preview", sa.String(600), nullable=True),
        sa.Column("output_preview", sa.String(600), nullable=True),
    )
    # The dashboard asks "last N minutes" (all teams) and "this team, last N minutes".
    op.create_index("ix_traces_created_at", "traces", ["created_at"])
    op.create_index("ix_traces_team_created_at", "traces", ["team_id", "created_at"])


def downgrade() -> None:
    op.drop_table("traces")
