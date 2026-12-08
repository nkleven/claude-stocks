"""Persist disable-only paper strategy controls.

Revision ID: 0016
Revises: 0015
"""

import sqlalchemy as sa
from alembic import op

from backend.database.base import JSONType, UTCDateTime

revision = "0016"
down_revision = "0015"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "paper_strategy_controls",
        sa.Column("strategy", sa.String(64), primary_key=True),
        sa.Column("disabled", sa.Boolean(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("updated_by", sa.String(64), nullable=False),
        sa.Column("updated_at", UTCDateTime(), nullable=False),
        sa.Column("review_since", UTCDateTime(), nullable=True),
        sa.Column("metrics", JSONType, nullable=False),
    )


def downgrade() -> None:
    op.drop_table("paper_strategy_controls")
