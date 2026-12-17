"""The scheduled worker, the leader lock, the live gate and the daily report
(simulated broker, SYNTHETIC bars)."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

import pytest

from backend.core.cache import MemoryCache
from backend.core.config import load_trading_config
from backend.core.enums import IngestionStatus, SignalAction
from backend.core.errors import (
    LiveTradingGateError,
    LiveTradingNotAuthorizedError,
    RiskControlStateError,
)
from backend.core.leader import LeaderLock
from backend.database.models import (
    AccountSnapshot,
    AutopilotState,
    DailyReport,
    Order,
    Trade,
    WorkerRun,
)
from backend.database.repositories.system import AuditRepository
from backend.execution.reports import (
    DailyReporter,
    PeriodReporter,
    period_bounds,
    period_summary_text,
)
from backend.execution.worker import TradingWorker
from tests.fixtures.trading import NOW, rows, sig


class FakeIngestion:
    def __init__(self, status=IngestionStatus.SUCCEEDED):
        self.calls = []
        self.status = status

    def ingest_bars(self, symbols, **kw):
        self.calls.append((list(symbols), kw))
        return SimpleNamespace(status=self.status, summary=lambda: {"symbols": len(symbols)})


@pytest.fixture
def setup(world, db, calendar, loaded):
    env = world.make()
    cache = MemoryCache(monotonic=lambda: world.clock.now().timestamp())
    ingestion = FakeIngestion()
    reporter = DailyReporter(db, loaded, world.clock, calendar, "paper")

    def worker(lock_cache=cache, **kw):
        return TradingWorker(
            db=db,
            trading_config=loaded,
            clock=world.clock,
            calendar=calendar,
            trading=env.svc,
            ingestion=ingestion,
            reporter=reporter,
            leader=LeaderLock(lock_cache, ttl_seconds=60),
            **kw,
        )

    return SimpleNamespace(env=env, cache=cache, ingestion=ingestion, worker=worker, **vars(world))


# -- leader lock -------------------------------------------------------------------------


def test_leader_lock_on_the_memory_cache():
    t = [0.0]
    cache = MemoryCache(monotonic=lambda: t[0])
    a, b = LeaderLock(cache, ttl_seconds=10), LeaderLock(cache, ttl_seconds=10)
    assert a.acquire() and not b.acquire()
    t[0] = 8
    assert a.acquire()  # renews
    t[0] = 15
    assert not b.acquire()  # renewed at 8: valid until 18
    t[0] = 30  # expired
    assert b.acquire() and not a.renew() and not a.held
    b.release()
    with pytest.raises(ValueError):
        LeaderLock(cache, ttl_seconds=1)


def test_heartbeat_renews_until_stopped():
    cache = MemoryCache()
    lock = LeaderLock(cache, ttl_seconds=3)
    assert lock.acquire()
    lock.start_heartbeat()
    lock.start_heartbeat()  # idempotent
    lock.release()
    assert not lock.held and cache.get(lock.key) is None


# -- the schedule ------------------------------------------------------------------------


def test_the_worker_runs_each_job_once_per_slot(setup, db, calendar, market, loaded):
    setup.signals.signals = [sig(calendar, market, "AAA")]
    w = setup.worker()
    first = w.tick()
    # The static universe has no stored bars for Tuesday: the missed slot is caught up.
    assert [j["job"] for j in first] == ["trading_cycle", "ingestion"]
    assert first[0]["status"] == "succeeded" and first[0]["submitted"] == 1
    assert w.tick() == []  # same slot: nothing due
    setup.clock.advance(timedelta(minutes=5))
    assert [j["job"] for j in w.tick()] == ["reconciliation"]
    setup.clock.advance(timedelta(minutes=10))  # 11:15: the next slot
    assert [j["job"] for j in w.tick()] == ["trading_cycle"]
    assert setup.broker.submissions == 1  # the signal was acted on once

    # After the close: ingestion at 17:00 and the report at 17:30, once each.
    setup.clock.set(datetime(2024, 7, 10, 21, 5, tzinfo=UTC))  # 17:05 ET
    jobs = w.tick()
    assert [j["job"] for j in jobs] == ["reconciliation", "ingestion"]
    symbols, kw = setup.ingestion.calls[1]
    universe = loaded.config.universe
    assert set(universe.symbols) | {universe.benchmark} <= set(symbols)
    assert kw["mode"] == "incremental" and len(setup.ingestion.calls) == 2
    setup.clock.set(datetime(2024, 7, 10, 21, 35, tzinfo=UTC))  # 17:35 ET
    jobs = w.tick()  # past close + 90 min: no more reconciliations today
    assert [j["job"] for j in jobs] == ["daily_report"]
    assert w.tick() == []
    kinds = [(r.kind, r.status) for r in rows(db, WorkerRun)]
    assert ("ingestion", "succeeded") in kinds and ("daily_report", "succeeded") in kinds
    assert DailyReporter(db, loaded, setup.clock, calendar, "paper").get(date(2024, 7, 10))


def test_opt_in_weekly_research_is_recorded_once_across_worker_restarts(
    setup,
    db,
    calendar,
    monkeypatch,
):
    from unittest.mock import Mock

    from backend.execution.model_maintenance import PaperModelMaintenance
    from backend.execution.schedule import WorkerSchedule

    maintenance = Mock(return_value=("succeeded", {"reason": "Synthetic test job"}))
    monkeypatch.setattr(PaperModelMaintenance, "run", maintenance)
    setup.clock.set(datetime(2024, 7, 10, 23, 0, tzinfo=UTC))
    worker = setup.worker(ai=Mock())
    worker.config = worker.config.model_copy(
        update={
            "ai": worker.config.ai.model_copy(update={"weekly_maintenance_enabled": True}),
        }
    )
    worker.schedule = WorkerSchedule(db, worker.config, calendar, "paper")
    assert any(job["job"] == "model_maintenance" for job in worker.tick())
    assert not any(job["job"] == "model_maintenance" for job in worker.tick())
    worker.leader.release()
    restarted = setup.worker(ai=Mock())
    restarted.config = worker.config
    restarted.schedule = WorkerSchedule(db, restarted.config, calendar, "paper")
    assert not any(job["job"] == "model_maintenance" for job in restarted.tick())
    maintenance.assert_called_once()
    model_runs = [row for row in rows(db, WorkerRun) if row.kind == "model_maintenance"]
    assert len(model_runs) == 1 and model_runs[0].config_sha256 == worker.config_sha256


def test_the_first_pass_reconciles_even_outside_the_session(setup, db):
    setup.clock.set(datetime(2024, 7, 13, 15, tzinfo=UTC))  # Saturday
    w = setup.worker()
    # Friday's missing bars are caught up once; nothing else is scheduled on a weekend.
    assert [j["job"] for j in w.tick()] == ["reconciliation", "ingestion"]
    assert w.tick() == []


def test_only_the_leader_works(setup, calendar, market):
    setup.signals.signals = [sig(calendar, market, "AAA")]
    leader, follower = setup.worker(), setup.worker()
    assert leader.tick()[0]["job"] == "trading_cycle"
    assert follower.tick() == [{"job": "none", "reason": "another worker holds the leader lock"}]
    assert setup.broker.submissions == 1


def test_shared_operator_progress_is_paper_only_and_owned_by_the_leader(setup):
    worker = setup.worker()
    key = "operator:worker:paper:simulated"
    worker._beat()
    assert setup.cache.get_json(key) is None
    assert worker.leader.acquire()
    worker._beat()
    report = setup.cache.get_json(key)
    assert report["at"] == setup.clock.now().isoformat()
    assert report["lock_key"] == worker.leader.key
    assert worker.leader.token not in str(report)
    setup.clock.advance(timedelta(seconds=1))
    worker.mode = "live"
    worker._beat()
    assert setup.cache.get_json(key) == report
    worker.leader.release()


def test_failed_jobs_are_retried_after_a_pause(setup, db):
    setup.ingestion.status = IngestionStatus.FAILED
    w = setup.worker()
    setup.clock.set(datetime(2024, 7, 10, 21, 5, tzinfo=UTC))
    assert [j["job"] for j in w.tick()] == ["reconciliation", "ingestion"]
    assert w.tick() == []  # failed a moment ago: not yet
    setup.ingestion.status = IngestionStatus.SUCCEEDED
    setup.clock.advance(timedelta(minutes=6))
    jobs = [j["job"] for j in w.tick()]
    assert "ingestion" in jobs and len(setup.ingestion.calls) == 2


def test_ancillary_feeds_run_each_cycle_or_week_and_are_persisted(setup, db):
    calls = []

    def ingest(kind):
        calls.append(kind)
        return "succeeded", {"reason": f"Scheduled {kind} ingestion"}

    recovery = SimpleNamespace(
        ingest=ingest, symbols=lambda: ["SPY"], repair=lambda day: {"data_gaps": {}}
    )
    worker = setup.worker(recovery=recovery)
    assert [j["job"] for j in worker.tick()] == [
        "news",
        "trading_cycle",
        "earnings",
        "instruments",
        "ingestion",  # catch-up for Tuesday's missing bars
    ]
    assert worker.tick() == []
    setup.clock.advance(timedelta(minutes=15))
    assert [j["job"] for j in worker.tick()] == ["news", "trading_cycle"]
    assert calls == ["news", "earnings", "instruments", "news"]
    assert {r.kind for r in rows(db, WorkerRun)} >= {"news", "earnings", "instruments"}


def test_next_job_waits_for_ingestion_before_analysis(setup):
    setup.ingestion.status = IngestionStatus.FAILED
    setup.clock.set(datetime(2024, 7, 10, 21, 5, tzinfo=UTC))
    scanner = SimpleNamespace(
        run=lambda **_: {"id": 1, "candidate_count": 0, "status": "succeeded"}
    )
    worker = setup.worker(scanner=scanner)
    worker.tick()
    next_job = worker.schedule.preview(setup.clock.now(), feeds_enabled=False)["next_job"]
    assert next_job["kind"] == "reconciliation"
    assert next_job["scheduled_at"] == setup.clock.now() + timedelta(minutes=5)
    setup.ingestion.status = IngestionStatus.SUCCEEDED
    setup.clock.advance(timedelta(minutes=6))
    assert [j["job"] for j in worker.tick()] == ["reconciliation", "ingestion", "market_analysis"]


def test_the_run_loop_stops_and_releases_the_lock(setup):
    import threading

    stop = threading.Event()
    w = setup.worker(poll_seconds=0.01)
    stop.set()
    w.run(stop)
    assert not w.leader.held


def test_pause_survives_worker_restart_and_preserves_exits(setup, db, calendar, market):
    setup.signals.signals = [sig(calendar, market, "AAA")]
    worker = setup.worker()
    assert worker.tick()[0]["submitted"] == 1
    autopilot = setup.env.svc.autopilot
    autopilot.change("paused", "trader", "Review tomorrow's entries")
    assert not autopilot.status()["entries_allowed"]
    assert autopilot.status()["exits_allowed"]
    assert setup.env.risk.controls().halted is False
    assert setup.env.risk.controls().kill_switch is False
    setup.signals.signals = [
        sig(calendar, market, "AAA", action=SignalAction.SELL),
        sig(calendar, market, "BBB"),
    ]
    setup.clock.advance(timedelta(minutes=15))
    worker.leader.release()
    restarted = setup.worker()
    assert restarted.tick()[0]["submitted"] == 1  # the exit only, still risk-approved
    assert rows(db, Trade)[0].status == "closed"
    assert not rows(db, Trade, symbol="BBB")
    assert rows(db, AutopilotState)[0].state == "paused"
    assert all(o.symbol == "AAA" for o in rows(db, Order))
    autopilot.change("running", "trader", "Finished reviewing entries")
    setup.clock.advance(timedelta(minutes=15))
    assert restarted.tick()[0]["submitted"] == 1
    assert rows(db, Trade, symbol="BBB")[0].status == "open"


def test_pause_does_not_stop_ingestion_analysis_reports_or_protective_stops(
    setup, db, calendar, market
):
    setup.signals.signals = [sig(calendar, market, "AAA")]
    w = setup.worker()
    w.tick()
    setup.env.svc.autopilot.change("paused", "trader", "Review entries")
    setup.prices["AAA"] = market["AAA"] * 0.95
    setup.clock.advance(timedelta(minutes=5))
    assert w.tick()[0]["job"] == "reconciliation"
    assert rows(db, Trade)[0].exit_reason == "stop_loss"
    setup.clock.set(datetime(2024, 7, 10, 21, 35, tzinfo=UTC))
    assert {j["job"] for j in w.tick()} == {"ingestion", "daily_report"}
    assert rows(db, AutopilotState)[0].state == "paused"


def test_halted_state_is_persisted_without_losing_operator_pause(setup, db):
    svc = setup.env.svc
    svc.autopilot.change("paused", "trader", "Review entries")
    setup.env.risk.activate_kill_switch("trader", "Investigate an unexpected order")
    svc.autopilot.sync()
    row = rows(db, AutopilotState)[0]
    assert row.state == "halted" and row.desired_state == "paused"
    with pytest.raises(RiskControlStateError, match="cannot clear"):
        svc.autopilot.change("running", "trader", "Try to clear the kill switch")
    setup.env.risk.deactivate_kill_switch("admin", "Investigated and safe")
    svc.autopilot.sync()
    assert rows(db, AutopilotState)[0].state == "paused"


def test_pause_between_risk_approval_and_submit_sends_no_entry(setup, calendar, market):
    svc = setup.env.svc
    setup.signals.signals = [sig(calendar, market, "AAA")]
    original = svc._decide

    def pause_after_approval(*args):
        decision = original(*args)
        svc.autopilot.change("paused", "trader", "Pause before the next submission")
        return decision

    svc._decide = pause_after_approval
    result = svc.run_cycle()
    assert result.count("submitted") == 0
    assert "Autopilot is paused" in result.proposals[0]["reason"]
    assert setup.broker.submissions == 0


def test_clean_shutdown_is_audited_and_restart_restores_requested_pause(setup, db):
    import threading

    worker = setup.worker()
    worker.tick()
    setup.env.svc.autopilot.change("paused", "trader", "Review entries")
    stop = threading.Event()
    stop.set()
    worker.run(stop)
    assert rows(db, AutopilotState)[0].state == "stopped"
    assert setup.env.svc.autopilot.status()["state"] == "stopped"
    setup.worker().tick()
    assert rows(db, AutopilotState)[0].state == "paused"
    with db.session() as s:
        event = AuditRepository(s).list(action="autopilot.stopped")[0]
        assert event.actor == "system" and event.details["reason"]


@pytest.mark.parametrize("mode", ["live", "backtest"])
def test_default_docker_worker_refuses_nonpaper_before_building_a_container(monkeypatch, mode):
    from typer.testing import CliRunner

    from backend import cli
    from backend.core.enums import TradingMode

    monkeypatch.setattr(
        cli, "get_settings", lambda: SimpleNamespace(trading_mode=TradingMode(mode))
    )

    def unexpected_container():
        pytest.fail("A non-paper autopilot must refuse before constructing a broker.")

    monkeypatch.setattr(cli, "_container", unexpected_container)
    out = CliRunner().invoke(cli.app, ["worker", "run", "--paper-only", "--once"])
    assert out.exit_code == 2 and "only in paper mode" in out.stderr


# -- daily report --------------------------------------------------------------------------


def test_daily_report_from_stored_records(setup, db, calendar, market, loaded):
    setup.signals.signals = [sig(calendar, market, "AAA")]
    setup.env.svc.run_cycle()
    setup.prices["AAA"] = market["AAA"] * 0.95
    setup.clock.advance(timedelta(minutes=5))
    setup.env.svc.reconcile("test")
    reporter = DailyReporter(db, loaded, setup.clock, calendar, "paper")
    report = reporter.generate(date(2024, 7, 10))
    trade = rows(db, Trade)[0]
    assert report["trades"]["realized_pnl"] == pytest.approx(trade.realized_pnl)
    assert report["trades"]["losers"] == 1 and report["trades"]["exit_reasons"] == {"stop_loss": 1}
    assert report["orders"]["by_leg"] == {"entry": 1}
    assert report["risk_decisions"]["approved"] == 1
    assert report["account"]["snapshots"] >= 2 and report["account"]["change"] < 0
    assert report["reconciliations"]["failed"] == 0
    assert "Nothing in this report is investment advice" in report["disclaimer"]
    assert reporter.get(date(2024, 7, 10))["session_date"] == "2024-07-10"
    assert reporter.list()[0]["session_date"] == "2024-07-10"
    # An empty day reports nulls, not invented numbers.
    empty = reporter.build(date(2024, 7, 11))
    assert empty["account"] is None and empty["trades"]["realized_pnl"] == 0.0


def test_initial_reports_are_isolated_across_paper_brokers(setup, db, calendar, loaded):
    day = date(2024, 7, 10)
    reporters = [
        DailyReporter(db, loaded, setup.clock, calendar, "paper", broker=broker)
        for broker in ("simulated", "alpaca")
    ]
    for reporter in reporters:
        reporter.generate(day)
    for reporter in reporters:
        assert reporter.get(day)["paper_run"]["broker"] == reporter.broker
        assert len(reporter.list()) == 1
    with db.session() as s:
        assert {(r.paper_run_id, r.broker) for r in s.query(DailyReport)} == {
            (0, "simulated"),
            (0, "alpaca"),
        }


def test_inflight_report_keeps_its_broker_namespace_after_connection_switch(
    setup, db, calendar, loaded, monkeypatch
):
    day = date(2024, 7, 10)
    reporter = DailyReporter(db, loaded, setup.clock, calendar, "paper", broker="simulated")
    build = reporter.build

    def build_then_switch(session_date):
        report = build(session_date)
        reporter.broker = "alpaca"
        return report

    monkeypatch.setattr(reporter, "build", build_then_switch)
    reporter.generate(day)
    assert reporter.get(day) is None
    assert (
        DailyReporter(db, loaded, setup.clock, calendar, "paper", broker="simulated").get(day)[
            "paper_run"
        ]["broker"]
        == "simulated"
    )


def test_period_bounds():
    assert period_bounds("weekly", date(2024, 7, 10)) == (date(2024, 7, 8), date(2024, 7, 14))
    assert period_bounds("weekly", date(2024, 12, 31)) == (date(2024, 12, 30), date(2025, 1, 5))
    assert period_bounds("monthly", date(2024, 2, 10)) == (date(2024, 2, 1), date(2024, 2, 29))
    assert period_bounds("monthly", date(2024, 12, 5)) == (date(2024, 12, 1), date(2024, 12, 31))
    with pytest.raises(ValueError):
        period_bounds("daily", date(2024, 7, 10))


def test_weekly_and_monthly_reports_from_stored_records(setup, db, calendar, market, loaded):
    setup.signals.signals = [sig(calendar, market, "AAA")]
    setup.env.svc.run_cycle()
    setup.prices["AAA"] = market["AAA"] * 0.95
    setup.clock.advance(timedelta(minutes=5))
    setup.env.svc.reconcile("test")
    trade = rows(db, Trade)[0]
    periods = PeriodReporter(DailyReporter(db, loaded, setup.clock, calendar, "paper"))
    week = periods.build("weekly", date(2024, 7, 10))
    assert (week["start_date"], week["end_date"]) == ("2024-07-08", "2024-07-14")
    assert week["sessions"] == 5
    assert week["trades"]["closed"] == 1 and week["trades"]["opened"] == 1
    assert week["trades"]["realized_pnl"] == pytest.approx(trade.realized_pnl)
    assert week["trades"]["win_rate"] == 0.0
    # Undefined ratios are null, never invented.
    assert week["trades"]["profit_factor"] is None and week["trades"]["average_win"] is None
    assert week["account"]["change"] < 0 and week["account"]["max_drawdown_in_period_pct"] > 0
    assert week["risk_decisions"]["approved"] == 1
    month = periods.build("monthly", date(2024, 7, 1))
    assert month["start_date"] == "2024-07-01" and month["trades"]["closed"] == 1
    text = period_summary_text(week)
    assert "Week 2024-07-08 to 2024-07-14" in text and "investment advice" in text
    empty = periods.build("weekly", date(2024, 7, 17))
    assert empty["account"] is None and empty["trades"]["closed"] == 0
    assert empty["trades"]["expectancy"] is None


def test_worker_sends_period_summaries_after_the_last_session(setup, calendar):
    class Recorder:
        def __init__(self):
            self.events = []

        def emit(self, kind, title, body, **kw):
            self.events.append((title, kw.get("dedup_key")))

    rec = Recorder()
    w = setup.worker(events=rec)
    wednesday = date(2024, 7, 10)
    w._report(wednesday, calendar.session(wednesday).close)
    assert [t for t, _ in rec.events] == ["Daily summary 2024-07-10 (paper)"]
    # Friday 2024-05-31 ends both a week and a month.
    friday = date(2024, 5, 31)
    w._report(friday, calendar.session(friday).close)
    keys = [k for _, k in rec.events[1:]]
    assert keys == [
        "daily-summary:paper:2024-05-31",
        "weekly-summary:paper:2024-05-27",
        "monthly-summary:paper:2024-05-01",
    ]


# -- live gate -----------------------------------------------------------------------------


def seed_track_record(db, calendar, days: int, trades: int):
    """SYNTHETIC paper history: one broker snapshot per session, closed trades."""
    d = date(2024, 1, 2)
    with db.session() as s:
        for i in range(days):
            ts = calendar.session(d).close
            s.add(
                AccountSnapshot(
                    ts=ts,
                    session_date=d,
                    mode="paper",
                    source="broker:simulated",
                    equity=100_000 + i * 10,
                    cash=100_000,
                    buying_power=100_000,
                    gross_exposure=0,
                    positions=0,
                    recorded_by="test",
                    recorded_at=ts,
                )
            )
            d = calendar.next_session(d)
        for i in range(trades):
            entry = Order(
                mode="paper",
                broker="simulated",
                client_order_id=f"seed-{i}",
                leg="entry",
                symbol="AAA",
                side="buy",
                intent="open",
                qty=10,
                order_type="market",
                order_class="bracket",
                time_in_force="gtc",
                status="filled",
                filled_qty=10,
                details={},
                created_at=NOW,
                updated_at=NOW,
            )
            s.add(entry)
            s.flush()
            s.add(
                Trade(
                    mode="paper",
                    symbol="AAA",
                    strategy="s1",
                    direction="long",
                    status="closed",
                    entry_order_id=entry.id,
                    qty=10,
                    entry_price=100.0,
                    entry_at=NOW,
                    exit_qty=10,
                    exit_price=101.0 if i % 2 else 99.0,
                    exit_at=NOW,
                    exit_reason="take_profit" if i % 2 else "stop_loss",
                    realized_pnl=10.0 if i % 2 else -10.0,
                    closed_at=NOW,
                    updated_at=NOW,
                )
            )


def test_live_authorization_needs_the_paper_track_record(setup, db, calendar):
    gate = setup.env.gate
    record = gate.track_record()
    assert record["trading_days"] >= 0 and not record["meets_minimums"]
    with pytest.raises(LiveTradingGateError, match="does not meet the minimums"):
        gate.authorize("admin", "ready")
    seed_track_record(db, calendar, days=60, trades=50)
    # Snapshots outside a session's regular hours add no trading day.
    later = date(2024, 6, 3)
    with db.session() as s:
        for ts in (
            calendar.session(later).close + timedelta(hours=1),  # after the close
            datetime(2024, 6, 8, 15, tzinfo=UTC),  # a Saturday, attributed to Friday
        ):
            s.add(
                AccountSnapshot(
                    ts=ts,
                    session_date=calendar.local_date(ts)
                    if calendar.is_session(calendar.local_date(ts))
                    else date(2024, 6, 7),
                    mode="paper",
                    source="broker:simulated",
                    equity=100_000,
                    cash=100_000,
                    buying_power=100_000,
                    gross_exposure=0,
                    positions=0,
                    recorded_by="test",
                    recorded_at=ts,
                )
            )
    record = gate.track_record()
    assert (record["trading_days"], record["closed_trades"]) == (60, 50)
    assert record["meets_minimums"] and record["realized_pnl"] == 0.0
    assert "not evidence of profitability" in record["note"]
    with pytest.raises(ValueError, match="reason"):
        gate.authorize("admin", " ")
    auth = gate.authorize("admin", "60 sessions reviewed")
    assert auth["config_sha256"] == setup.env.svc.trading.sha256
    with pytest.raises(LiveTradingGateError, match="already authorized"):
        gate.authorize("admin", "again")
    status = gate.status()
    # Authorized, but this process runs in paper mode: nothing switches by itself.
    assert status["authorization"]["id"] == auth["id"]
    assert not status["live_orders_allowed"]
    assert "TRADING_MODE is not live" in status["blocking"]
    with pytest.raises(LiveTradingNotAuthorizedError):
        gate.require()
    assert setup.env.risk.account_mode == "paper"
    revoked = gate.revoke("admin", "pause")
    assert revoked["revoked"][0]["revoked_by"] == "admin"
    with pytest.raises(LiveTradingGateError, match="no active"):
        gate.revoke("admin", "again")
    with db.session() as s:
        acts = {e.action for e in AuditRepository(s).list()}
    assert {"live.authorized", "live.revoked"} <= acts


def test_live_authorization_is_void_after_a_config_change(world, db, calendar, tmp_path):
    from backend.core.config import (
        DEFAULT_TRADING_CONFIG,
        LIVE_TRADING_CONFIRMATION_PHRASE,
        load_settings,
    )
    from backend.execution.live_gate import LiveGate

    seed_track_record(db, calendar, days=60, trades=50)
    live = load_settings(
        _env_file=None,
        trading_mode="live",
        live_trading_enabled=True,
        live_trading_confirmation=LIVE_TRADING_CONFIRMATION_PHRASE,
        broker="alpaca",
        alpaca_live_api_key_id="LIVEKEY",
        alpaca_live_api_secret_key="LIVESECRET",
    )
    original = load_trading_config(DEFAULT_TRADING_CONFIG)
    gate = LiveGate(db, live, original, world.clock)
    gate.authorize("admin", "reviewed")
    gate.require()  # every gate passes
    assert gate.status()["live_orders_allowed"]

    changed = tmp_path / "trading.yaml"
    changed.write_text(
        DEFAULT_TRADING_CONFIG.read_text().replace("min_closed_trades: 50", "min_closed_trades: 51")
    )
    other = LiveGate(db, live, load_trading_config(changed), world.clock)
    with pytest.raises(LiveTradingNotAuthorizedError, match="no administrator authorization"):
        other.require()
    assert other.status()["void_authorizations"]


def test_no_authorization_while_halted_or_killed(setup, db, calendar):
    seed_track_record(db, calendar, days=60, trades=50)
    setup.env.risk.activate_kill_switch("ops", "drill")
    with pytest.raises(LiveTradingGateError, match="kill switch"):
        setup.env.gate.authorize("admin", "reviewed")


def test_orders_are_not_marked_with_signals_from_other_modes(setup, db, calendar, market):
    setup.signals.signals = [sig(calendar, market, "AAA", action=SignalAction.BUY)]
    setup.env.svc.run_cycle()
    assert {o.mode for o in rows(db, Order)} == {"paper"}


def test_market_analysis_runs_once_after_ingestion(setup, db):
    calls = []

    class Regime:
        def record(self, actor):
            calls.append(("regime", actor))
            return {"regime": "unknown"}

    class Scanner:
        def run(self, triggered_by):
            calls.append(("scanner", triggered_by))
            return {"id": 7, "candidate_count": 0, "status": "succeeded"}

    w = setup.worker(regime=Regime(), scanner=Scanner())
    setup.clock.set(datetime(2024, 7, 10, 21, 5, tzinfo=UTC))  # 17:05 ET
    jobs = [j["job"] for j in w.tick()]
    assert jobs[-2:] == ["ingestion", "market_analysis"]
    assert calls == [("regime", "worker"), ("scanner", "worker")]
    w.tick()
    assert len(calls) == 2  # once per session
    run = next(r for r in rows(db, WorkerRun) if r.kind == "market_analysis")
    assert run.status == "succeeded" and run.summary["scanner_run_id"] == 7


@pytest.mark.parametrize("outcome", ["ok", "error"])
def test_claude_trader_step_runs_after_the_scanner_and_never_fails_the_job(setup, db, outcome):
    calls = []

    class Scanner:
        def run(self, triggered_by):
            calls.append("scanner")
            return {"id": 7, "candidate_count": 0, "status": "succeeded"}

    class Claude:
        enabled = True

        def run(self, *, as_of, actor):
            calls.append(("claude", as_of, actor))
            # The real service never raises; it reports problems as a status.
            return {"status": outcome, "call_id": 1}

    w = setup.worker(scanner=Scanner(), claude_trader=Claude())
    setup.clock.set(datetime(2024, 7, 10, 21, 5, tzinfo=UTC))
    w.tick()
    assert calls == ["scanner", ("claude", setup.clock.now(), "worker")]
    run = next(r for r in rows(db, WorkerRun) if r.kind == "market_analysis")
    assert run.status == "succeeded" and run.summary["claude_trader"]["status"] == outcome


def test_market_analysis_waits_for_ingestion(setup, db):
    calls = []

    class Scanner:
        def run(self, triggered_by):
            calls.append(triggered_by)
            return {"id": 1, "candidate_count": 0, "status": "succeeded"}

    setup.ingestion.status = IngestionStatus.FAILED
    w = setup.worker(scanner=Scanner())
    setup.clock.set(datetime(2024, 7, 10, 21, 5, tzinfo=UTC))
    jobs = [j["job"] for j in w.tick()]
    assert "market_analysis" not in jobs and calls == []


@pytest.mark.parametrize("scanner_status", ["partial", "failed"])
def test_worker_propagates_scanner_status_without_rescanning_terminal_result(
    setup, db, scanner_status
):
    calls = []

    class Scanner:
        def run(self, triggered_by):
            calls.append(triggered_by)
            return {"id": 9, "candidate_count": 0, "status": scanner_status}

    w = setup.worker(scanner=Scanner())
    setup.clock.set(datetime(2024, 7, 10, 21, 5, tzinfo=UTC))
    result = next(j for j in w.tick() if j["job"] == "market_analysis")
    assert result["status"] == scanner_status
    record = next(r for r in rows(db, WorkerRun) if r.kind == "market_analysis")
    assert record.summary["scanner_status"] == scanner_status
    setup.clock.advance(timedelta(minutes=6))
    assert "market_analysis" not in [j["job"] for j in w.tick()]
    w.leader.release()
    restarted = setup.worker(scanner=Scanner())
    assert "market_analysis" not in [j["job"] for j in restarted.tick()]
    restarted.leader.release()
    assert calls == ["worker"]
    assert setup.broker.submissions == 0


def test_worker_waits_for_completed_bars_even_when_ingestion_is_scheduled_early(setup, loaded):
    calls = []

    class Scanner:
        def run(self, triggered_by):
            calls.append(triggered_by)
            return {"id": 1, "candidate_count": 0, "status": "succeeded"}

    w = setup.worker(scanner=Scanner())
    w.config = loaded.config.model_copy(
        update={
            "schedule": loaded.config.schedule.model_copy(update={"daily_ingestion_time": "12:00"})
        }
    )
    setup.clock.set(datetime(2024, 7, 10, 16, 5, tzinfo=UTC))  # 12:05 ET
    assert "ingestion" in [j["job"] for j in w.tick()]
    assert calls == []
    setup.clock.set(datetime(2024, 7, 10, 20, 1, tzinfo=UTC))
    assert "market_analysis" in [j["job"] for j in w.tick()]
    assert calls == ["worker"]


def test_worker_retries_scanner_infrastructure_errors(setup):
    calls = []

    class Scanner:
        def run(self, triggered_by):
            calls.append(triggered_by)
            if len(calls) == 1:
                raise RuntimeError("database temporarily unavailable")
            return {"id": 1, "candidate_count": 0, "status": "succeeded"}

    w = setup.worker(scanner=Scanner())
    setup.clock.set(datetime(2024, 7, 10, 21, 5, tzinfo=UTC))
    first = next(j for j in w.tick() if j["job"] == "market_analysis")
    assert first["status"] == "failed"
    assert w.tick() == []
    setup.clock.advance(timedelta(minutes=6))
    second = next(j for j in w.tick() if j["job"] == "market_analysis")
    assert second["status"] == "succeeded" and len(calls) == 2


def test_scanner_failure_is_not_downgraded_by_monitoring_failure(setup, db):
    class Scanner:
        def run(self, triggered_by):
            return {"id": 2, "candidate_count": 0, "status": "failed"}

    class Monitor:
        def run(self):
            raise RuntimeError("monitor unavailable")

    setup.clock.set(datetime(2024, 7, 10, 21, 5, tzinfo=UTC))
    w = setup.worker(scanner=Scanner(), monitor=Monitor())
    result = next(j for j in w.tick() if j["job"] == "market_analysis")
    assert result["status"] == "failed"
    record = next(r for r in rows(db, WorkerRun) if r.kind == "market_analysis")
    assert record.summary["scanner_status"] == "failed"
    assert "monitor unavailable" in record.summary["monitoring_error"]


def test_the_run_loop_marks_progress_for_the_health_endpoint(setup):
    import threading

    from backend.execution.worker_health import WorkerHeartbeat

    t = [0.0]
    hb = WorkerHeartbeat(max_stall_seconds=60, monotonic=lambda: t[0])
    stop = threading.Event()
    w = setup.worker(poll_seconds=0.01, heartbeat=hb)
    passes = []
    real_tick = w.tick

    def tick():
        passes.append(1)
        if len(passes) == 2:
            stop.set()
        return real_tick()

    w.tick = tick
    w.run(stop)
    healthy, body = hb.status()
    assert body["passes"] == 2
    assert not healthy  # a stopped worker is not live


# -- first-run catch-up ------------------------------------------------------------------


class _Scanner:
    def __init__(self):
        self.calls = []

    def run(self, triggered_by):
        self.calls.append(triggered_by)
        return {"id": 11, "candidate_count": 0, "status": "succeeded"}


def _store_daily_bars(db, symbols, day, calendar):
    from backend.database.models import PriceBar
    from backend.database.repositories.market import InstrumentRepository

    ts = calendar.daily_bar_timestamp(day)
    with db.session() as s:
        for symbol in symbols:
            inst = InstrumentRepository(s).get_or_create(symbol, ts)
            s.add(
                PriceBar(
                    instrument_id=inst.id,
                    timeframe="1Day",
                    adjustment="all",
                    ts=ts,
                    open=10,
                    high=11,
                    low=9,
                    close=10,
                    volume=1000,
                    provider="test",
                    feed_type="historical",
                    available_at=calendar.session(day).close,
                    ingested_at=calendar.session(day).close,
                )
            )


def loaded_ingest_time(worker):
    return worker.config.schedule.daily_ingestion_time


def test_weekend_setup_catches_up_data_and_scan_before_the_next_open(setup, db, calendar):
    """A fresh install finished on Saturday trades Monday: Friday's bars and scan run now."""
    scanner = _Scanner()
    setup.clock.set(datetime(2024, 7, 13, 15, tzinfo=UTC))  # Saturday
    w = setup.worker(scanner=scanner)
    assert [j["job"] for j in w.tick()] == ["reconciliation", "ingestion", "market_analysis"]
    assert scanner.calls == ["worker"]
    friday_slot = w.schedule.at(date(2024, 7, 12), loaded_ingest_time(w))
    runs = {r.kind: r for r in rows(db, WorkerRun)}
    assert runs["ingestion"].slot == friday_slot and runs["ingestion"].status == "succeeded"
    assert runs["market_analysis"].slot == friday_slot
    setup.clock.advance(timedelta(hours=20))  # Sunday: nothing is repeated
    assert [j["job"] for j in w.tick()] == []
    assert len(setup.ingestion.calls) == 1 and scanner.calls == ["worker"]


def test_pre_open_setup_catches_up_the_previous_session(setup, db):
    scanner = _Scanner()
    setup.clock.set(datetime(2024, 7, 10, 11, tzinfo=UTC))  # Wednesday 07:00 ET
    w = setup.worker(scanner=scanner)
    jobs = [j["job"] for j in w.tick()]
    assert jobs[-2:] == ["ingestion", "market_analysis"]
    tuesday_slot = w.schedule.at(date(2024, 7, 9), loaded_ingest_time(w))
    assert {r.slot for r in rows(db, WorkerRun) if r.kind == "ingestion"} == {tuesday_slot}


def test_catch_up_scan_is_not_run_after_the_next_open(setup, db):
    """A scan finished after the open cannot feed that session's frozen watchlist."""
    scanner = _Scanner()
    w = setup.worker(scanner=scanner)  # Wednesday 11:00 ET, session open
    jobs = [j["job"] for j in w.tick()]
    assert "ingestion" in jobs and "market_analysis" not in jobs
    assert scanner.calls == []


def test_no_catch_up_when_the_last_session_is_already_stored(setup, db, calendar, loaded):
    _store_daily_bars(db, loaded.config.universe.all_symbols(), date(2024, 7, 12), calendar)
    setup.clock.set(datetime(2024, 7, 13, 15, tzinfo=UTC))  # Saturday
    w = setup.worker(scanner=_Scanner())
    assert [j["job"] for j in w.tick()] == ["reconciliation"]
    assert setup.ingestion.calls == []


def test_failed_catch_up_is_retried_after_the_pause(setup, db):
    setup.ingestion.status = IngestionStatus.FAILED
    setup.clock.set(datetime(2024, 7, 13, 15, tzinfo=UTC))  # Saturday
    w = setup.worker()
    assert "ingestion" in [j["job"] for j in w.tick()]
    assert "ingestion" not in [j["job"] for j in w.tick()]  # inside the retry pause
    setup.ingestion.status = IngestionStatus.SUCCEEDED
    setup.clock.advance(timedelta(minutes=6))
    assert "ingestion" in [j["job"] for j in w.tick()]
    assert len(setup.ingestion.calls) == 2


def test_no_catch_up_without_a_price_history_provider(setup):
    """Nothing to fetch from: no failing job (and alert) every retry pause."""
    from backend.core.errors import CapabilityNotSupportedError

    def unavailable(capability):
        raise CapabilityNotSupportedError("no provider is configured for bars")

    setup.ingestion.registry = SimpleNamespace(get=unavailable)
    setup.clock.set(datetime(2024, 7, 13, 15, tzinfo=UTC))  # Saturday
    w = setup.worker()
    assert [j["job"] for j in w.tick()] == ["reconciliation"]
    assert setup.ingestion.calls == []
