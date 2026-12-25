"""A/B routing: experiments per team, the arm on every trace, and user feedback per request.

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-25
"""

import sqlalchemy as sa
from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "ab_tests",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("team_id", sa.Uuid(), sa.ForeignKey("teams.id", ondelete="CASCADE"), nullable=False),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("control_model", sa.String(100), nullable=False),
        sa.Column("variant_model", sa.String(100), nullable=False),
        sa.Column("variant_percent", sa.Integer(), nullable=False),  # share of "auto" traffic sent to the variant
        sa.Column("status", sa.String(20), nullable=False, server_default="running"),  # running | stopped
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("stopped_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("variant_percent BETWEEN 1 AND 99", name="ck_ab_tests_percent"),
        sa.CheckConstraint("control_model <> variant_model", name="ck_ab_tests_two_models"),
    )
    # At most ONE running experiment per team: two at once would split the same traffic twice.
    op.create_index("ux_ab_tests_one_running", "ab_tests", ["team_id"], unique=True,
                    postgresql_where=sa.text("status = 'running'"))

    op.add_column("traces", sa.Column("ab_test_id", sa.Uuid(), nullable=True))
    op.add_column("traces", sa.Column("ab_arm", sa.String(10), nullable=True))  # control | variant
    op.create_index("ix_traces_ab_test_id", "traces", ["ab_test_id"])

    # 👍/👎 from the app's users, by request id. A separate table, not a trace column: feedback can arrive
    # BEFORE the trace worker has written the trace row (traces are async).
    op.create_table(
        "trace_feedback",
        sa.Column("request_id", sa.Uuid(), primary_key=True),
        sa.Column("team_id", sa.Uuid(), sa.ForeignKey("teams.id", ondelete="CASCADE"), nullable=False),
        sa.Column("score", sa.SmallInteger(), nullable=False),  # 1 = good, -1 = bad
        sa.Column("comment", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("score IN (-1, 1)", name="ck_trace_feedback_score"),
    )


def downgrade() -> None:
    op.drop_table("trace_feedback")
    op.drop_index("ix_traces_ab_test_id", "traces")
    op.drop_column("traces", "ab_arm")
    op.drop_column("traces", "ab_test_id")
    op.drop_index("ux_ab_tests_one_running", "ab_tests")
    op.drop_table("ab_tests")
