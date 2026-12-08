"""Paper recovery on explicitly synthetic bars and a simulated broker."""

from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

import pytest
from alembic import command
from alembic.config import Config

from backend.core.cache import MemoryCache
from backend.core.clock import FixedClock
from backend.core.config import DEFAULT_TRADING_CONFIG, load_trading_config
from backend.core.enums import Timeframe
from backend.core.errors import BrokerUnavailableError, RiskControlStateError
from backend.data.ingestion import IngestionService
from backend.data.providers.registry import ProviderRegistry
from backend.data.service import MarketDataService
from backend.database.models import AutopilotState, RiskState
from backend.database.repositories.system import AuditRepository
from backend.database.session import MIGRATIONS_DIR
from backend.execution.recovery import PaperDataRecovery
from tests.fixtures import FakeProvider, synthetic_daily_bars
from tests.fixtures.trading import rows, sig


def test_broker_pause_persists_until_clean_reconciliation_and_preserves_manual_pause(
    world, db, monkeypatch
):
    env = world.make()
    account = env.broker.get_account

    def offline():
        raise BrokerUnavailableError("simulated", "synthetic timeout")

    monkeypatch.setattr(env.broker, "get_account", offline)
    assert env.svc.reconcile().status == "failed"
    assert env.svc.reconcile().status == "failed"
    assert rows(db, AutopilotState)[0].broker_paused
    with db.session() as s:
        assert len(AuditRepository(s).list(action="autopilot.broker_paused")) == 1
    env.svc.autopilot.change("paused", "trader", "Review today's entries")
    env.svc.autopilot.broker_health(clean=False, failed=False, reason="Still discrepancies")
    assert rows(db, AutopilotState)[0].broker_paused
    monkeypatch.setattr(env.broker, "get_account", account)
    assert env.svc.reconcile().status == "ok"
    assert not rows(db, AutopilotState)[0].broker_paused
    assert env.svc.autopilot.status()["state"] == "paused"
    assert env.svc.reconcile().status == "ok"
    with db.session() as s:
        assert len(AuditRepository(s).list(action="autopilot.broker_recovered")) == 1


def test_clock_outage_does_not_report_premature_recovery(world, db, monkeypatch):
    env = world.make()
    clock = env.broker.get_clock

    def offline():
        raise BrokerUnavailableError("simulated", "synthetic clock timeout")

    monkeypatch.setattr(env.broker, "get_clock", offline)
    env.svc.reconcile()
    env.svc.reconcile()
    assert rows(db, AutopilotState)[0].broker_paused
    with db.session() as s:
        assert not AuditRepository(s).list(action="autopilot.broker_recovered")
    monkeypatch.setattr(env.broker, "get_clock", clock)
    env.svc.reconcile()
    assert not rows(db, AutopilotState)[0].broker_paused


def seed_daily_halt(world, *, preopen=True):
    env = world.make()
    env.svc.reconcile()
    world.broker.cash = 98_000
    world.clock.advance(timedelta(minutes=5))
    env.svc.reconcile()
    assert env.risk.controls().halt_reason == "daily_loss"
    if preopen:
        world.clock.set(datetime(2024, 7, 11, 13, 5, tzinfo=UTC))
        env.svc.reconcile()
        assert env.risk.controls().halted
    world.clock.set(datetime(2024, 7, 11, 13, 30, tzinfo=UTC))
    return env


def test_daily_halt_clears_at_next_open_only_after_preopen_and_current_clean_reconciliation(
    world, db
):
    env = seed_daily_halt(world)
    assert env.svc.reconcile().status == "ok"
    assert not env.risk.controls().halted
    risk = rows(db, RiskState)[0]
    assert risk.peak_equity == 100_000  # never erase drawdown, unlike an admin reset
    assert risk.last_reset_by == "system"
    assert not env.risk.auto_clear_daily_loss_halt()
    with db.session() as s:
        event = AuditRepository(s).list(action="risk.daily_loss_auto_cleared")[0]
        assert "pre-open" in event.details["reason"]


@pytest.mark.parametrize("block", ["no_preopen", "kill_switch", "drawdown", "disabled", "live"])
def test_daily_halt_recovery_cannot_clear_other_controls(world, db, block):
    env = seed_daily_halt(world, preopen=block != "no_preopen")
    if block == "kill_switch":
        env.risk.activate_kill_switch("trader", "Investigate")
    elif block == "drawdown":
        world.broker.cash = 90_000
    elif block == "disabled":
        env.risk.config = env.risk.config.model_copy(
            update={
                "autopilot": env.risk.config.autopilot.model_copy(
                    update={"auto_clear_daily_loss_halt": False}
                )
            }
        )
    elif block == "live":
        env.risk.account_mode = "live"
    env.svc.reconcile()
    assert env.risk.controls().halted
    if block == "drawdown":
        assert env.risk.controls().halt_reason == "drawdown"
    with db.session() as s:
        assert not AuditRepository(s).list(action="risk.daily_loss_auto_cleared")


def test_recovery_requires_current_clean_reconciliation(world, monkeypatch):
    env = seed_daily_halt(world)

    def offline():
        raise BrokerUnavailableError("simulated", "synthetic timeout")

    monkeypatch.setattr(world.broker, "get_account", offline)
    env.svc.reconcile()
    assert env.risk.controls().halted


@pytest.fixture
def data_recovery(db, calendar):
    clock = FixedClock(datetime(2024, 7, 10, 22, tzinfo=UTC))
    loaded = load_trading_config(DEFAULT_TRADING_CONFIG)
    config = loaded.config.model_copy(
        update={
            "universe": loaded.config.universe.model_copy(
                update={
                    "symbols": ["AAA", "BBB"],
                    "benchmark": "AAA",
                    "market_indexes": [],
                    "sector_etfs": {},
                }
            ),
            "autopilot": loaded.config.autopilot.model_copy(update={"gap_lookback_sessions": 4}),
            "data": loaded.config.data.model_copy(update={"routing": {}}),
        }
    )
    provider = FakeProvider(clock, calendar)
    registry = ProviderRegistry({"fake": provider}, {})
    cache = MemoryCache()
    ingestion = IngestionService(db, registry, config, clock, calendar, cache)
    market = MarketDataService(db, registry, config, clock, calendar, cache)
    start, end = date(2024, 7, 5), date(2024, 7, 10)
    for symbol in ("AAA", "BBB"):
        provider.bars[symbol] = synthetic_daily_bars(symbol, start, end, calendar)
    recovery = PaperDataRecovery(db, config, clock, calendar, ingestion, market, "paper")
    return SimpleNamespace(
        recovery=recovery,
        ingestion=ingestion,
        market=market,
        provider=provider,
        start=start,
        end=end,
        config=config,
        clock=clock,
        registry=registry,
    )


def test_gap_repair_fills_interior_holes_not_just_latest_bar(data_recovery):
    d = data_recovery
    full = d.provider.bars["AAA"]
    d.provider.bars["AAA"] = [full[0], full[-1]]
    d.ingestion.ingest_bars(["AAA"], mode="full")
    assert (
        len(
            d.market.gaps("AAA", Timeframe.DAY_1, d.config.data.bar_adjustment, d.start, d.end)[
                "missing"
            ]
        )
        == 2
    )
    d.provider.bars["AAA"] = full
    details = d.recovery.repair(d.end)
    assert details["attempts"]["AAA"] == 1
    assert details["data_gaps"] == {}
    assert (
        d.market.gaps("AAA", Timeframe.DAY_1, d.config.data.bar_adjustment, d.start, d.end)[
            "missing"
        ]
        == []
    )


def test_gap_retries_are_bounded_and_failure_is_symbol_local(data_recovery, db):
    d = data_recovery
    d.provider.bars["AAA"] = []
    details = d.recovery.repair(d.end)
    assert details["attempts"]["AAA"] == 2
    assert "AAA" in details["data_gaps"] and "BBB" not in details["data_gaps"]
    with db.session() as s:
        event = AuditRepository(s).list(action="autopilot.data_repair")[0]
        assert event.actor == "system" and event.details["reason"]


def test_optional_data_feeds_are_explicitly_reported_and_paper_only(data_recovery):
    d = data_recovery
    assert d.recovery.ingest("news")[0] == "succeeded"
    d.registry.providers.clear()
    status, summary = d.recovery.ingest("earnings")
    assert status == "partial" and summary["provider_configured"] is False
    d.recovery.mode = "live"
    with pytest.raises(RiskControlStateError, match="paper-only"):
        d.recovery.repair(d.end)
    with pytest.raises(RiskControlStateError, match="paper-only"):
        d.recovery.ingest("news")


def test_unresolved_data_gaps_skip_only_affected_entry(world, calendar, market, db):
    from backend.database.repositories.trading import WorkerRunRepository

    env = world.make()
    with db.session() as s:
        run = WorkerRunRepository(s).start(
            mode="paper",
            kind="ingestion",
            slot=world.clock.now(),
            triggered_by="system",
            started_at=world.clock.now(),
        )
        run.status, run.summary = "partial", {"data_gaps": {"AAA": ["2024-07-08"]}}
        failed = WorkerRunRepository(s).start(
            mode="paper",
            kind="ingestion",
            slot=world.clock.now() + timedelta(days=1),
            triggered_by="system",
            started_at=world.clock.now(),
        )
        failed.status = "failed"
    world.signals.signals = [sig(calendar, market, "AAA"), sig(calendar, market, "BBB")]
    result = env.svc.run_cycle()
    assert result.count("submitted") == 1
    assert "unresolved gaps" in next(p for p in result.proposals if p["symbol"] == "AAA")["reason"]
    with db.session() as s:
        latest = WorkerRunRepository(s).latest_gap_check("paper")
        assert latest.id == run.id
        repaired = WorkerRunRepository(s).start(
            mode="paper",
            kind="ingestion",
            slot=world.clock.now() + timedelta(days=2),
            triggered_by="system",
            started_at=world.clock.now(),
        )
        repaired.status, repaired.summary = "succeeded", {"data_gaps": {}}
        s.flush()
        assert WorkerRunRepository(s).latest_gap_check("paper").id == repaired.id


def test_recovery_migration_round_trip_matches_models(db):
    cfg = Config()
    cfg.set_main_option("script_location", str(MIGRATIONS_DIR))
    cfg.set_main_option("sqlalchemy.url", db.url.replace("%", "%%"))
    command.downgrade(cfg, "0014")
    command.upgrade(cfg, "head")
    command.check(cfg)
