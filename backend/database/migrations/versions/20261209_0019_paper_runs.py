"""Retained paper-account episodes and resumable reset requests.

Revision ID: 0019
Revises: 0018
"""

import sqlalchemy as sa
from alembic import op

from backend.database.base import BigIntPK, UTCDateTime

revision = "0019"
down_revision = "0018"
branch_labels = None
depends_on = None
RECORDS = ("account_snapshots", "risk_decisions", "orders", "trades", "reconciliations", "worker_runs")


def upgrade() -> None:
    op.create_table(
        "paper_runs",
        sa.Column("id", BigIntPK, primary_key=True, autoincrement=True),
        sa.Column("broker", sa.String(16), nullable=False),
        sa.Column("label", sa.String(80), nullable=False),
        sa.Column("is_legacy", sa.Boolean(), nullable=False),
        sa.Column("started_at", UTCDateTime(), nullable=False),
        sa.Column("ended_at", UTCDateTime(), nullable=True),
        sa.Column("actor", sa.String(64), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
    )
    op.create_index("uq_paper_runs_active", "paper_runs", ["broker"], unique=True,
                    postgresql_where=sa.text("ended_at IS NULL"),
                    sqlite_where=sa.text("ended_at IS NULL"))
    op.create_index("uq_paper_runs_legacy", "paper_runs", ["broker"], unique=True,
                    postgresql_where=sa.text("is_legacy"), sqlite_where=sa.text("is_legacy"))
    op.create_table(
        "paper_reset_requests",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("broker", sa.String(16), nullable=False),
        sa.Column("expected_run_id", BigIntPK, nullable=False),
        sa.Column("label", sa.String(80), nullable=False),
        sa.Column("actor", sa.String(64), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("stage", sa.String(16), nullable=False),
        sa.Column("new_run_id", BigIntPK, sa.ForeignKey("paper_runs.id"), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.Column("updated_at", UTCDateTime(), nullable=False),
        sa.CheckConstraint("status IN ('pending', 'failed', 'completed')", name="valid_status"),
        sa.CheckConstraint("stage IN ('closing', 'archived', 'completed')", name="valid_stage"),
    )
    op.create_index(
        "uq_paper_reset_requests_unfinished", "paper_reset_requests", ["broker"], unique=True,
        postgresql_where=sa.text("status <> 'completed'"), sqlite_where=sa.text("status <> 'completed'"),
    )
    for table in RECORDS:
        with op.batch_alter_table(table) as batch:
            batch.add_column(sa.Column("paper_run_id", BigIntPK, nullable=True))
            batch.create_foreign_key(f"fk_{table}_paper_run_id_paper_runs", "paper_runs",
                                     ["paper_run_id"], ["id"])
            batch.create_index(f"ix_{table}_paper_run_id", ["paper_run_id"])
    with op.batch_alter_table("worker_runs") as batch:
        batch.add_column(sa.Column("broker", sa.String(16), nullable=True))
    with op.batch_alter_table("daily_reports") as batch:
        batch.drop_constraint("uq_daily_reports_mode_session_date", type_="unique")
        batch.add_column(sa.Column("paper_run_id", BigIntPK, nullable=False, server_default="0"))
        batch.create_unique_constraint("uq_daily_reports_mode_session_date_paper_run_id",
                                       ["mode", "session_date", "paper_run_id"])
        batch.create_check_constraint("non_negative_run", "paper_run_id >= 0")


def downgrade() -> None:
    # One legacy report per date can survive the older schema. Refuse an ambiguous downgrade.
    bind = op.get_bind()
    duplicate = bind.execute(sa.text(
        "SELECT mode, session_date FROM daily_reports GROUP BY mode, session_date HAVING count(*) > 1"
    )).first()
    if duplicate is not None:
        raise RuntimeError("Export paper-run reports before downgrade: dates overlap between runs.")
    with op.batch_alter_table("daily_reports") as batch:
        batch.drop_constraint("uq_daily_reports_mode_session_date_paper_run_id", type_="unique")
        batch.drop_constraint(op.f("ck_daily_reports_non_negative_run"), type_="check")
        batch.drop_column("paper_run_id")
        batch.create_unique_constraint("uq_daily_reports_mode_session_date", ["mode", "session_date"])
    with op.batch_alter_table("worker_runs") as batch:
        batch.drop_column("broker")
    for table in reversed(RECORDS):
        with op.batch_alter_table(table) as batch:
            batch.drop_index(f"ix_{table}_paper_run_id")
            batch.drop_constraint(f"fk_{table}_paper_run_id_paper_runs", type_="foreignkey")
            batch.drop_column("paper_run_id")
    op.drop_table("paper_reset_requests")
    op.drop_table("paper_runs")
