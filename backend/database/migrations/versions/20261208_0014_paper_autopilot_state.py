"""Persistent paper autopilot control.

Revision ID: 0014
Revises: 0013
"""

import sqlalchemy as sa
from alembic import op

from backend.database.base import UTCDateTime

revision = "0014"
down_revision = "0013"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "autopilot_state",
        sa.Column("id", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("desired_state", sa.String(16), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("desired_reason", sa.Text(), nullable=False),
        sa.Column("updated_at", UTCDateTime(), nullable=False),
        sa.Column("updated_by", sa.String(64), nullable=False),
        sa.CheckConstraint("id = 1", name="singleton"),
        sa.CheckConstraint(
            "state IN ('running', 'paused', 'halted', 'stopped')", name="valid_state"
        ),
        sa.CheckConstraint(
            "desired_state IN ('running', 'paused', 'stopped')", name="valid_desired_state"
        ),
        sa.PrimaryKeyConstraint("id"),
    )


def downgrade() -> None:
    op.drop_table("autopilot_state")
