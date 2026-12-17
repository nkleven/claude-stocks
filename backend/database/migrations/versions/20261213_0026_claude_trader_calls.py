"""Audit table for the paper-only claude_trader strategy's Claude API calls.

Revision ID: 0026
Revises: 0025
"""

import sqlalchemy as sa
from alembic import op

from backend.database.base import BigIntPK, JSONType, UTCDateTime

revision = "0026"
down_revision = "0025"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "claude_trader_calls",
        sa.Column("id", BigIntPK, primary_key=True, autoincrement=True),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.Column("as_of", UTCDateTime(), nullable=False),
        sa.Column("session_date", sa.Date(), nullable=False),
        sa.Column("for_session", sa.Date(), nullable=False),
        sa.Column("mode", sa.String(8), nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("api_called", sa.Boolean(), nullable=False),
        sa.Column("model_requested", sa.String(64), nullable=False),
        sa.Column("model_used", sa.String(64), nullable=True),
        sa.Column("effort", sa.String(16), nullable=False),
        sa.Column("prompt_version", sa.String(16), nullable=False),
        sa.Column("prompt_sha256", sa.String(64), nullable=True),
        sa.Column("system_prompt", sa.Text(), nullable=True),
        sa.Column("context", JSONType, nullable=True),
        sa.Column("raw_response", sa.Text(), nullable=True),
        sa.Column("parsed", JSONType, nullable=True),
        sa.Column("decisions", JSONType, nullable=False),
        sa.Column("dropped", JSONType, nullable=False),
        sa.Column("stop_reason", sa.String(32), nullable=True),
        sa.Column("request_id", sa.String(128), nullable=True),
        sa.Column("input_tokens", sa.Integer(), nullable=False),
        sa.Column("output_tokens", sa.Integer(), nullable=False),
        sa.Column("cache_read_tokens", sa.Integer(), nullable=False),
        sa.Column("cache_creation_tokens", sa.Integer(), nullable=False),
        sa.Column("cost_usd", sa.Float(), nullable=False),
        sa.Column("duration_ms", sa.Integer(), nullable=False),
        sa.Column("config_sha256", sa.String(64), nullable=False),
        sa.Column("actor", sa.String(64), nullable=False),
        sa.CheckConstraint("mode IN ('paper', 'live')", name="valid_mode"),
        sa.CheckConstraint("cost_usd >= 0", name="non_negative_cost"),
    )
    op.create_index("ix_claude_trader_calls_created_at", "claude_trader_calls", ["created_at"])
    op.create_index(
        "ix_claude_trader_calls_for_session", "claude_trader_calls", ["for_session", "status"]
    )


def downgrade() -> None:
    op.drop_index("ix_claude_trader_calls_for_session", table_name="claude_trader_calls")
    op.drop_index("ix_claude_trader_calls_created_at", table_name="claude_trader_calls")
    op.drop_table("claude_trader_calls")
