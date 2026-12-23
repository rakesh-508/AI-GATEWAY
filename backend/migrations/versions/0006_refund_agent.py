"""Reference refund agent: a mock orders database; session id on traces.

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-23
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # The agent's OWN data (a stand-in for Tomato's real orders service), not the platform's.
    op.create_table(
        "agent_orders",
        sa.Column("id", sa.String(20), primary_key=True),          # "1042"
        sa.Column("customer_name", sa.String(100), nullable=False),
        sa.Column("customer_phone", sa.String(20), nullable=False),
        sa.Column("restaurant", sa.String(100), nullable=False),
        sa.Column("items", postgresql.JSONB(), nullable=False),
        sa.Column("amount_inr", sa.Numeric(10, 2), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),         # delivered | cancelled | out_for_delivery
        sa.Column("delivered_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_table(
        "agent_refunds",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("order_id", sa.String(20), sa.ForeignKey("agent_orders.id"), nullable=False, unique=True),
        sa.Column("amount_inr", sa.Numeric(10, 2), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("session_id", sa.String(64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_table(
        "agent_escalations",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("order_id", sa.String(20), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("session_id", sa.String(64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    # Group the traces of one agent conversation (several LLM calls) under one id.
    op.add_column("traces", sa.Column("session_id", sa.String(64), nullable=True))
    op.create_index("ix_traces_session_id", "traces", ["session_id"])


def downgrade() -> None:
    op.drop_index("ix_traces_session_id", "traces")
    op.drop_column("traces", "session_id")
    op.drop_table("agent_escalations")
    op.drop_table("agent_refunds")
    op.drop_table("agent_orders")
