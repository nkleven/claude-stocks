"""Bind newly verified paper runs to an account fingerprint without guessing legacy identity.

Revision ID: 0024
Revises: 0023
"""

import sqlalchemy as sa
from alembic import op

revision = "0024"
down_revision = "0023"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "paper_runs", sa.Column("account_fingerprint", sa.String(64), nullable=True)
    )


def downgrade() -> None:
    count = op.get_bind().scalar(
        sa.text("SELECT COUNT(*) FROM paper_runs WHERE account_fingerprint IS NOT NULL")
    )
    if count:
        raise RuntimeError(
            "Cannot discard verified paper-account identities. Export and retain these runs "
            "before choosing a schema that cannot represent their account provenance."
        )
    with op.batch_alter_table("paper_runs") as batch:
        batch.drop_column("account_fingerprint")
