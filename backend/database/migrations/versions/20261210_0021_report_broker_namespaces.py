"""Separate broker report namespaces before enabling paper connection changes.

Revision ID: 0021
Revises: 0020
"""

from datetime import UTC, datetime

import sqlalchemy as sa
from alembic import op

from backend.database.base import BigIntPK, JSONType, UTCDateTime

revision = "0021"
down_revision = "0020"
branch_labels = None
depends_on = None
OLD = "uq_daily_reports_mode_session_date_paper_run_id"
NEW = "uq_daily_reports_mode_session_date_paper_run_id_broker"


def upgrade() -> None:
    with op.batch_alter_table("daily_reports") as batch:
        batch.drop_constraint(OLD, type_="unique")
        batch.add_column(sa.Column("broker", sa.String(16), nullable=False, server_default=""))
        batch.create_unique_constraint(NEW, ["mode", "session_date", "paper_run_id", "broker"])
    bind = op.get_bind()
    reports = sa.table(
        "daily_reports", sa.column("id", BigIntPK), sa.column("mode", sa.String()),
        sa.column("paper_run_id", BigIntPK), sa.column("broker", sa.String()),
        sa.column("report", JSONType),
    )
    runs = dict(bind.execute(sa.text("SELECT id, broker FROM paper_runs")).all())
    audit = sa.table(
        "audit_events", sa.column("ts", UTCDateTime()), sa.column("actor", sa.String()),
        sa.column("action", sa.String()), sa.column("entity_type", sa.String()),
        sa.column("entity_id", sa.String()), sa.column("details", JSONType),
    )
    now = datetime.now(UTC)
    for row in bind.execute(sa.select(reports).where(reports.c.mode == "paper")).mappings():
        document = row["report"]
        provenance = document.get("paper_run") if isinstance(document, dict) else None
        hinted = provenance.get("broker") if isinstance(provenance, dict) else None
        tracked = runs.get(row["paper_run_id"])
        broker = tracked or hinted
        if (
            broker not in ("alpaca", "simulated")
            or (tracked is not None and hinted is not None and tracked != hinted)
        ):
            broker = ""
        bind.execute(reports.update().where(reports.c.id == row["id"]).values(broker=broker))
        bind.execute(audit.insert().values(
            ts=now, actor="system", action="report.broker_namespace_migrated",
            entity_type="daily_report", entity_id=str(row["id"]),
            details={
                "broker": broker or None,
                "reason": (
                    "Preserve explicit paper-run or embedded broker provenance."
                    if broker else
                    "Legacy broker provenance is unavailable/conflicting; preserve the report "
                    "unattributed, outside every connected account's reports."
                ),
            },
        ))


def downgrade() -> None:
    duplicate = op.get_bind().execute(sa.text(
        "SELECT mode, session_date, paper_run_id FROM daily_reports "
        "GROUP BY mode, session_date, paper_run_id HAVING count(*) > 1"
    )).first()
    if duplicate is not None:
        raise RuntimeError("Export broker-separated reports before downgrade: dates overlap.")
    with op.batch_alter_table("daily_reports") as batch:
        batch.drop_constraint(NEW, type_="unique")
        batch.drop_column("broker")
        batch.create_unique_constraint(OLD, ["mode", "session_date", "paper_run_id"])
