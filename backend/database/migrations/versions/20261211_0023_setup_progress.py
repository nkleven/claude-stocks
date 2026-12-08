"""Resumable first-run acknowledgements; entries remain gated until completion.

Revision ID: 0023
Revises: 0022
"""

import sqlalchemy as sa
from alembic import op

from backend.database.base import JSONType, UTCDateTime

revision = "0023"
down_revision = "0022"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "setup_state",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("progress", JSONType, nullable=False),
        sa.Column("completed_at", UTCDateTime(), nullable=True),
        sa.Column("updated_at", UTCDateTime(), nullable=False),
        sa.Column("updated_by", sa.String(64), nullable=False),
        sa.CheckConstraint("id = 1", name="singleton"),
        sa.CheckConstraint("version > 0", name="positive_version"),
    )


def downgrade() -> None:
    op.drop_table("setup_state")
