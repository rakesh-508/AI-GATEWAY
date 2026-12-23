"""Semantic cache: pgvector extension, cache_entries table, per-team cache settings.

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-23
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None

DIMENSIONS = 768


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")  # pgvector: a column type for embeddings + distance operators

    op.add_column("teams", sa.Column("cache_enabled", sa.Boolean(), nullable=False, server_default=sa.true()))
    op.add_column("teams", sa.Column("cache_threshold", sa.Float(), nullable=False, server_default="0.95"))
    op.add_column("teams", sa.Column("cache_ttl_s", sa.Integer(), nullable=False, server_default="3600"))

    op.create_table(
        "cache_entries",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("team_id", sa.Uuid(), sa.ForeignKey("teams.id", ondelete="CASCADE"), nullable=False),
        sa.Column("context_hash", sa.String(64), nullable=False),  # model + earlier messages + settings, exact
        sa.Column("question", sa.Text(), nullable=False),          # the last user message (already PII-free)
        sa.Column("numbers", postgresql.JSONB(), nullable=False, server_default="[]"),
        sa.Column("model", sa.String(100), nullable=False),
        sa.Column("response", postgresql.JSONB(), nullable=False),
        sa.Column("hits", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.execute(f"ALTER TABLE cache_entries ADD COLUMN embedding vector({DIMENSIONS}) NOT NULL")
    # Lookups are always "this team + this exact context": a B-tree narrows to a few rows,
    # then pgvector compares only those. (An HNSW index is the upgrade when one context has many thousands.)
    op.create_index("ix_cache_entries_lookup", "cache_entries", ["team_id", "context_hash", "expires_at"])


def downgrade() -> None:
    op.drop_table("cache_entries")
    op.drop_column("teams", "cache_ttl_s")
    op.drop_column("teams", "cache_threshold")
    op.drop_column("teams", "cache_enabled")
