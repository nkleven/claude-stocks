"""Worker job ``market_analysis``; trades.trailing_stop for the live exit policy.

Revision ID: 0009
Revises: 0008
Create Date: 2026-12-07 12:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0009"
down_revision: str | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

OLD = "kind IN ('trading_cycle', 'ingestion', 'daily_report')"
NEW = "kind IN ('trading_cycle', 'ingestion', 'daily_report', 'market_analysis')"


def _swap(condition: str) -> None:
    with op.batch_alter_table("worker_runs", schema=None) as batch_op:
        batch_op.drop_constraint(op.f("ck_worker_runs_valid_kind"), type_="check")
        batch_op.create_check_constraint("valid_kind", condition)


def upgrade() -> None:
    _swap(NEW)
    with op.batch_alter_table("trades", schema=None) as batch_op:
        batch_op.add_column(sa.Column("trailing_stop", sa.Float(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("trades", schema=None) as batch_op:
        batch_op.drop_column("trailing_stop")
    op.execute("DELETE FROM worker_runs WHERE kind = 'market_analysis'")
    _swap(OLD)
