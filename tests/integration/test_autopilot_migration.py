"""Migration 0014 round-trips on the selected SQLite or PostgreSQL test database."""

from datetime import timedelta

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from sqlalchemy import inspect, text

from backend.database.models import DailyReport, PaperRun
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


def test_account_identity_downgrade_refuses_to_discard_verified_run(db, clock):
    fingerprint = "a" * 64
    with db.session() as s:
        run = PaperRun(
            broker="simulated",
            account_fingerprint=fingerprint,
            label="Verified paper account",
            is_legacy=False,
            started_at=clock.now(),
            actor="admin",
            reason="Retain verified account provenance.",
        )
        s.add(run)
        s.flush()
        run_id = run.id
    cfg = Config()
    cfg.set_main_option("script_location", str(MIGRATIONS_DIR))
    cfg.set_main_option("sqlalchemy.url", db.url.replace("%", "%%"))
    with pytest.raises(RuntimeError, match="verified paper-account identities"):
        command.downgrade(cfg, "0023")
    command.upgrade(cfg, "head")
    command.check(cfg)
    with db.session() as s:
        assert s.get(PaperRun, run_id).account_fingerprint == fingerprint


def test_report_namespace_migration_preserves_provenance_or_keeps_history_unattributed(db, clock):
    cfg = Config()
    cfg.set_main_option("script_location", str(MIGRATIONS_DIR))
    cfg.set_main_option("sqlalchemy.url", db.url.replace("%", "%%"))
    command.downgrade(cfg, "0020")
    table = sa.Table("daily_reports", sa.MetaData(), autoload_with=db.engine)
    documents = [
        {"legacy_evidence": "Unknown source; never guess a connected account."},
        {"paper_run": {"broker": "simulated"}, "legacy_evidence": "Known simulator report."},
    ]
    with db.engine.begin() as conn:
        for offset, document in enumerate(documents):
            conn.execute(
                table.insert().values(
                    mode="paper",
                    paper_run_id=0,
                    session_date=clock.now().date() + timedelta(days=offset),
                    report=document,
                    created_at=clock.now(),
                    updated_at=clock.now(),
                )
            )
    for _ in range(2):
        command.upgrade(cfg, "head")
        command.check(cfg)
        with db.session() as s:
            reports = list(s.query(DailyReport).order_by(DailyReport.id))
            assert [r.broker for r in reports] == ["", "simulated"]
            assert [r.report for r in reports] == documents
        command.downgrade(cfg, "0020")
    command.upgrade(cfg, "head")
    command.check(cfg)


def test_report_namespace_downgrade_refuses_to_discard_a_brokers_same_date_report(db, clock):
    with db.session() as s:
        for broker in ("alpaca", "simulated"):
            s.add(
                DailyReport(
                    mode="paper",
                    broker=broker,
                    paper_run_id=0,
                    session_date=clock.now().date(),
                    report={"paper_run": {"broker": broker}},
                    created_at=clock.now(),
                    updated_at=clock.now(),
                )
            )
    cfg = Config()
    cfg.set_main_option("script_location", str(MIGRATIONS_DIR))
    cfg.set_main_option("sqlalchemy.url", db.url.replace("%", "%%"))
    with pytest.raises(RuntimeError, match="dates overlap"):
        command.downgrade(cfg, "0020")
    command.upgrade(cfg, "head")
    command.check(cfg)
    with db.session() as s:
        assert {r.broker for r in s.query(DailyReport)} == {"alpaca", "simulated"}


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
    command.upgrade(cfg, "head")
    with db.session() as s:
        assert {r.paper_run_id: r.report for r in s.query(DailyReport)} == {
            0: {"run_evidence": 0},
            2: {"run_evidence": 2},
        }
    command.check(cfg)
