"""Persist broker entry suspension and ancillary data jobs.

Revision ID: 0015
Revises: 0014
"""

import sqlalchemy as sa
from alembic import op

revision = "0015"
down_revision = "0014"
branch_labels = None
depends_on = None

OLD = "kind IN ('trading_cycle', 'ingestion', 'daily_report', 'market_analysis')"
NEW = "kind IN ('trading_cycle', 'ingestion', 'daily_report', 'market_analysis', 'news', 'earnings', 'instruments')"


def _jobs(condition: str) -> None:
    with op.batch_alter_table("worker_runs") as batch:
        batch.drop_constraint(op.f("ck_worker_runs_valid_kind"), type_="check")
        batch.create_check_constraint("valid_kind", condition)


def upgrade() -> None:
    op.add_column(
        "autopilot_state",
        sa.Column("broker_paused", sa.Boolean(), server_default=sa.false(), nullable=False),
    )
    op.add_column("autopilot_state", sa.Column("broker_reason", sa.Text(), nullable=True))
    _jobs(NEW)


def downgrade() -> None:
    op.execute("DELETE FROM worker_runs WHERE kind IN ('news', 'earnings', 'instruments')")
    _jobs(OLD)
    with op.batch_alter_table("autopilot_state") as batch:
        batch.drop_column("broker_reason")
        batch.drop_column("broker_paused")
