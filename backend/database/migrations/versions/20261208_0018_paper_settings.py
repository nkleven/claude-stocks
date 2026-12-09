"""Versioned tighten-only paper settings.

Revision ID: 0018
Revises: 0017
"""

import sqlalchemy as sa
from alembic import op

from backend.database.base import JSONType, UTCDateTime

revision = "0018"
down_revision = "0017"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "paper_settings_versions",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=False),
        sa.Column("base_sha256", sa.String(64), nullable=False),
        sa.Column("config_sha256", sa.String(64), nullable=False),
        sa.Column("overlay", JSONType, nullable=False),
        sa.Column("actor", sa.String(64), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("rollback_of", sa.Integer(), nullable=True),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.CheckConstraint("id > 0", name="positive_version"),
    )
    with op.batch_alter_table("worker_runs") as batch:
        batch.add_column(sa.Column("config_sha256", sa.String(64), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("worker_runs") as batch:
        batch.drop_column("config_sha256")
    op.drop_table("paper_settings_versions")
