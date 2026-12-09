"""Freeze paper-session watchlists and link entry-order provenance.

Revision ID: 0017
Revises: 0016
"""

import sqlalchemy as sa
from alembic import op

from backend.database.base import BigIntPK, JSONType, UTCDateTime

revision = "0017"
down_revision = "0016"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "session_watchlists",
        sa.Column("id", BigIntPK, primary_key=True, autoincrement=True),
        sa.Column("session_date", sa.Date(), nullable=False),
        sa.Column("universe_mode", sa.String(8), nullable=False),
        sa.Column("scanner_run_id", BigIntPK, sa.ForeignKey("scanner_runs.id"), nullable=True),
        sa.Column("entries", JSONType, nullable=False),
        sa.Column("config_sha256", sa.String(64), nullable=False),
        sa.Column("details", JSONType, nullable=False),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.UniqueConstraint("session_date"),
        sa.CheckConstraint(
            "universe_mode IN ('static', 'scanner', 'both')", name="valid_universe_mode"
        ),
    )
    with op.batch_alter_table("orders") as batch:
        batch.add_column(sa.Column("watchlist_id", BigIntPK, nullable=True))
        batch.add_column(sa.Column("scanner_candidate_id", BigIntPK, nullable=True))
        batch.create_foreign_key(
            "fk_orders_watchlist_id_session_watchlists",
            "session_watchlists",
            ["watchlist_id"],
            ["id"],
        )
        batch.create_foreign_key(
            "fk_orders_scanner_candidate_id_scanner_candidates",
            "scanner_candidates",
            ["scanner_candidate_id"],
            ["id"],
        )
        batch.create_index("ix_orders_watchlist_id", ["watchlist_id"])
        batch.create_index("ix_orders_scanner_candidate_id", ["scanner_candidate_id"])


def downgrade() -> None:
    with op.batch_alter_table("orders") as batch:
        batch.drop_index("ix_orders_scanner_candidate_id")
        batch.drop_index("ix_orders_watchlist_id")
        batch.drop_constraint(
            "fk_orders_scanner_candidate_id_scanner_candidates", type_="foreignkey"
        )
        batch.drop_constraint("fk_orders_watchlist_id_session_watchlists", type_="foreignkey")
        batch.drop_column("scanner_candidate_id")
        batch.drop_column("watchlist_id")
    op.drop_table("session_watchlists")
