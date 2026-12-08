"""Migration 0014 round-trips on the selected SQLite or PostgreSQL test database."""

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import inspect, text

from backend.database.models import DailyReport
from backend.database.session import MIGRATIONS_DIR
from backend.settings import PaperSettings
from tests.fixtures.trading import sig


def test_autopilot_upgrade_downgrade_upgrade_matches_orm(db):
    cfg = Config()
    cfg.set_main_option("script_location", str(MIGRATIONS_DIR))
    cfg.set_main_option("sqlalchemy.url", db.url.replace("%", "%%"))
    assert "autopilot_state" in inspect(db.engine).get_table_names()
    command.downgrade(cfg, "0013")
    assert "autopilot_state" not in inspect(db.engine).get_table_names()
    command.upgrade(cfg, "head")
    command.check(cfg)


def test_settings_and_run_schema_roundtrip_preserves_populated_order_ledger(
    db,
    world,
    market,
    calendar,
    loaded,
):
    world.signals.signals = [sig(calendar, market, "AAA", "s1")]
    env = world.make()
    assert env.svc.run_cycle().count("submitted") == 1
    settings = PaperSettings(db, loaded, world.clock, "paper")
    settings.save({"risk": {"max_open_positions": 3}}, 0, "admin:test", "Reviewed smaller runs")
    cfg = Config()
    cfg.set_main_option("script_location", str(MIGRATIONS_DIR))
    cfg.set_main_option("sqlalchemy.url", db.url.replace("%", "%%"))
    with db.engine.connect() as conn:
        orders = conn.execute(text("SELECT id, client_order_id, qty FROM orders ORDER BY id")).all()
        trades = conn.execute(text("SELECT id, entry_order_id, qty FROM trades ORDER BY id")).all()
    command.downgrade(cfg, "0017")
    assert "paper_settings_versions" not in inspect(db.engine).get_table_names()
    assert "paper_runs" not in inspect(db.engine).get_table_names()
    command.upgrade(cfg, "head")
    command.check(cfg)
    with db.engine.connect() as conn:
        assert (
            conn.execute(text("SELECT id, client_order_id, qty FROM orders ORDER BY id")).all()
            == orders
        )
        assert (
            conn.execute(text("SELECT id, entry_order_id, qty FROM trades ORDER BY id")).all()
            == trades
        )


def test_downgrade_refuses_overlapping_run_reports_without_losing_evidence(db, clock):
    with db.session() as s:
        for run in (0, 2):
            s.add(
                DailyReport(
                    mode="paper",
                    paper_run_id=run,
                    session_date=clock.now().date(),
                    report={"run_evidence": run},
                    created_at=clock.now(),
                    updated_at=clock.now(),
                )
            )
    cfg = Config()
    cfg.set_main_option("script_location", str(MIGRATIONS_DIR))
    cfg.set_main_option("sqlalchemy.url", db.url.replace("%", "%%"))
    with pytest.raises(RuntimeError, match="dates overlap"):
        command.downgrade(cfg, "0018")
    with db.session() as s:
        assert {r.paper_run_id: r.report for r in s.query(DailyReport)} == {
            0: {"run_evidence": 0},
            2: {"run_evidence": 2},
        }
    command.upgrade(cfg, "head")
    command.check(cfg)
