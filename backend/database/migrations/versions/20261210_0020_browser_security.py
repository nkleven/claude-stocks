"""One-use MFA recovery codes and revocation of pre-cookie sessions.

Revision ID: 0020
Revises: 0019
"""

import sqlalchemy as sa
from alembic import op

from backend.database.base import BigIntPK, UTCDateTime

revision = "0020"
down_revision = "0019"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "mfa_recovery_codes",
        sa.Column("user_id", BigIntPK, sa.ForeignKey("users.id"), primary_key=True),
        sa.Column("digest", sa.String(64), primary_key=True),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.Column("used_at", UTCDateTime(), nullable=True),
    )
    op.execute("UPDATE users SET token_version = token_version + 1")


def downgrade() -> None:
    op.drop_table("mfa_recovery_codes")
