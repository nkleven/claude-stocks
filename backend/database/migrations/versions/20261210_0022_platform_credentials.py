"""Versioned, vault-encrypted single-account setup credentials.

Revision ID: 0022
Revises: 0021
"""

import sqlalchemy as sa
from alembic import op

from backend.database.base import UTCDateTime

revision = "0022"
down_revision = "0021"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "platform_secrets",
        sa.Column("name", sa.String(64), primary_key=True),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("ciphertext", sa.Text(), nullable=True),
        sa.Column("fingerprint", sa.String(8), nullable=True),
        sa.Column("updated_at", UTCDateTime(), nullable=False),
        sa.Column("updated_by", sa.String(64), nullable=False),
        sa.CheckConstraint("version > 0", name="positive_version"),
    )


def downgrade() -> None:
    op.drop_table("platform_secrets")
