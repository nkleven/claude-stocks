"""Record the opt-in paper model maintenance job without deleting history.

Revision ID: 0025
Revises: 0024
"""

import sqlalchemy as sa
from alembic import op

revision = "0025"
down_revision = "0024"
branch_labels = None
depends_on = None

OLD = (
    "kind IN ('trading_cycle', 'ingestion', 'daily_report', 'market_analysis', "
    "'news', 'earnings', 'instruments')"
)
NEW = OLD[:-1] + ", 'model_maintenance')"


def _change(condition: str, length: int) -> None:
    with op.batch_alter_table("worker_runs") as batch:
        batch.drop_constraint(op.f("ck_worker_runs_valid_kind"), type_="check")
        batch.alter_column(
            "kind",
            existing_type=sa.String(32 if length == 16 else 16),
            type_=sa.String(length),
            existing_nullable=False,
        )
        batch.create_check_constraint("valid_kind", condition)


def upgrade() -> None:
    _change(NEW, 32)


def downgrade() -> None:
    if (
        op.get_bind()
        .execute(sa.text("SELECT id FROM worker_runs WHERE kind = 'model_maintenance' LIMIT 1"))
        .first()
        is not None
    ):
        raise RuntimeError("Archive model-maintenance job evidence before downgrading.")
    _change(OLD, 16)
