"""Shadow traffic (G3): copy a sample of a team's real requests to a candidate model and compare.

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-26
"""

import sqlalchemy as sa
from alembic import op

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "shadow_tests",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("team_id", sa.Uuid(), sa.ForeignKey("teams.id", ondelete="CASCADE"), nullable=False),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("candidate_model", sa.String(100), nullable=False),
        sa.Column("sample_percent", sa.Integer(), nullable=False),  # share of the team's requests copied
        sa.Column("status", sa.String(20), nullable=False, server_default="running"),  # running | stopped
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("stopped_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("sample_percent BETWEEN 1 AND 100", name="ck_shadow_tests_percent"),
    )
    op.create_index("ux_shadow_tests_one_running", "shadow_tests", ["team_id"], unique=True,
                    postgresql_where=sa.text("status = 'running'"))

    # One row per copied request: what production answered vs what the candidate answered.
    op.create_table(
        "shadow_results",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("shadow_test_id", sa.Uuid(), sa.ForeignKey("shadow_tests.id", ondelete="CASCADE"), nullable=False),
        sa.Column("team_id", sa.Uuid(), nullable=False),
        sa.Column("request_id", sa.Uuid(), nullable=False),  # the real request (its trace id); no FK: traces are async
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("primary_model", sa.String(100), nullable=False),
        sa.Column("candidate_model", sa.String(100), nullable=False),
        sa.Column("primary_latency_ms", sa.Float(), nullable=True),
        sa.Column("candidate_latency_ms", sa.Float(), nullable=True),
        sa.Column("primary_cost_inr", sa.Numeric(12, 6), nullable=False, server_default="0"),
        sa.Column("candidate_cost_inr", sa.Numeric(12, 6), nullable=False, server_default="0"),
        sa.Column("primary_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("candidate_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("status", sa.String(20), nullable=False),  # ok | error
        sa.Column("error_code", sa.String(50), nullable=True),
        sa.Column("exact_match", sa.Boolean(), nullable=True),
        sa.Column("similarity", sa.Float(), nullable=True),       # meaning: cosine of the two answers' embeddings
        sa.Column("text_similarity", sa.Float(), nullable=True),  # wording: 0..1, works without an embedder
        sa.Column("primary_preview", sa.Text(), nullable=True),   # PII-redacted, first 500 chars
        sa.Column("candidate_preview", sa.Text(), nullable=True),
    )
    op.create_index("ix_shadow_results_test", "shadow_results", ["shadow_test_id", "created_at"])


def downgrade() -> None:
    op.drop_index("ix_shadow_results_test", "shadow_results")
    op.drop_table("shadow_results")
    op.drop_index("ux_shadow_tests_one_running", "shadow_tests")
    op.drop_table("shadow_tests")
