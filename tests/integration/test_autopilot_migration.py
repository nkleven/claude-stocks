"""Migration 0014 round-trips on the selected SQLite or PostgreSQL test database."""

from alembic import command
from alembic.config import Config
from sqlalchemy import inspect

from backend.database.session import MIGRATIONS_DIR


def test_autopilot_upgrade_downgrade_upgrade_matches_orm(db):
    cfg = Config()
    cfg.set_main_option("script_location", str(MIGRATIONS_DIR))
    cfg.set_main_option("sqlalchemy.url", db.url.replace("%", "%%"))
    assert "autopilot_state" in inspect(db.engine).get_table_names()
    command.downgrade(cfg, "0013")
    assert "autopilot_state" not in inspect(db.engine).get_table_names()
    command.upgrade(cfg, "head")
    command.check(cfg)
