"""Daily scanner audit, evaluations, settings and concurrent-run protection.

Revision ID: 0012
Revises: 0011
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0012"
down_revision = "0011"
branch_labels = None
depends_on = None
JSON = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")
PK = sa.BigInteger().with_variant(sa.Integer(), "sqlite")


def upgrade():
    with op.batch_alter_table("scanner_runs") as batch:
        batch.drop_constraint(op.f("ck_scanner_runs_valid_status"), type_="check")
        batch.create_check_constraint(
            op.f("ck_scanner_runs_valid_status"),
            "status IN ('running', 'succeeded', 'partial', 'failed')",
        )
        batch.add_column(sa.Column("claim_key", sa.String(80), nullable=True))
        batch.add_column(sa.Column("audit", JSON, nullable=False, server_default="{}"))
        batch.create_unique_constraint("uq_scanner_runs_claim_key", ["claim_key"])
    # Legacy running rows have no lease semantics and cannot safely be resumed.
    op.execute(
        "UPDATE scanner_runs SET status='failed', "
        "error='Interrupted legacy scan; explicitly rerun after migration' WHERE status='running'"
    )
    op.create_index(
        "uq_scanner_running_session", "scanner_runs", ["session_date"], unique=True,
        postgresql_where=sa.text("status = 'running'"),
        sqlite_where=sa.text("status = 'running'"),
    )
    op.create_table(
        "scanner_evaluations",
        sa.Column("id", PK, primary_key=True, autoincrement=True),
        sa.Column("run_id", PK, sa.ForeignKey("scanner_runs.id", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("symbol", sa.String(16), nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("snapshot", JSON, nullable=False),
        sa.UniqueConstraint("run_id", "symbol"),
    )
    op.create_index("ix_scanner_evaluations_run_id", "scanner_evaluations", ["run_id"])
    op.create_index("ix_scanner_evaluations_status", "scanner_evaluations", ["status"])
    op.create_index(
        "ix_scanner_evaluations_symbol_run", "scanner_evaluations", ["symbol", "run_id"]
    )
    op.create_table(
        "scanner_settings",
        sa.Column("id", PK, primary_key=True, autoincrement=True),
        sa.Column("config", JSON, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("actor", sa.String(64), nullable=False),
    )


def downgrade():
    op.drop_table("scanner_settings")
    op.drop_table("scanner_evaluations")
    op.drop_index("uq_scanner_running_session", table_name="scanner_runs")
    op.execute("UPDATE scanner_runs SET status='failed' WHERE status='partial'")
    with op.batch_alter_table("scanner_runs") as batch:
        batch.drop_constraint("uq_scanner_runs_claim_key", type_="unique")
        batch.drop_column("claim_key")
        batch.drop_column("audit")
        batch.drop_constraint(op.f("ck_scanner_runs_valid_status"), type_="check")
        batch.create_check_constraint(
            op.f("ck_scanner_runs_valid_status"),
            "status IN ('running', 'succeeded', 'failed')",
        )
