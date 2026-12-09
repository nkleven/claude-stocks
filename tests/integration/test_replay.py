"""Real-worker automation evidence from SYNTHETIC history, never paper results."""

import json
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import numpy as np
import pytest
from sqlalchemy import func, select

from backend.brokerages.simulated import SimulatedBroker
from backend.container import AppContainer
from backend.core.cache import MemoryCache, RedisCache
from backend.core.calendar import get_calendar
from backend.core.clock import FixedClock
from backend.core.config import LIVE_TRADING_CONFIRMATION_PHRASE, load_settings
from backend.core.enums import Adjustment, Timeframe
from backend.core.errors import BrokerUnavailableError, ConfigurationError, ProviderUnavailableError
from backend.core.jobs import JobManager
from backend.core.leader import LeaderLock
from backend.core.provenance import document_fingerprint
from backend.data.providers.registry import ProviderRegistry
from backend.database.models import (
    EarningsEvent,
    Instrument,
    NewsArticle,
    Order,
    PaperResetRequest,
    PaperRun,
    PriceBar,
    ScannerRun,
    SessionWatchlist,
    Trade,
    WorkerRun,
)
from backend.database.repositories.system import AuditRepository
from backend.database.session import Database
from backend.execution.paper_reset import CONFIRMATION, PaperAccountReset
from backend.execution.replay import WorkerReplay
from backend.execution.replay_data import ReplayData
from backend.execution.reports import PeriodReporter
from backend.execution.worker import TradingWorker
from tests.fixtures import frame_from_closes, start_for, store_frame


@pytest.fixture
def history(db, calendar, loaded, tmp_path):
    sessions = calendar.sessions(date(2024, 1, 16), date(2024, 5, 1))[:60]
    config = loaded.config
    config = config.model_copy(
        update={
            "universe": config.universe.model_copy(update={"symbols": ["AAPL"]}),
            "scanner": config.scanner.model_copy(update={"universe_source": "provider"}),
            "schedule": config.schedule.model_copy(update={"trading_window_end": "10:00"}),
        }
    )
    trading = loaded.model_copy(update={"config": config})
    n = 600 + len(sessions)
    for symbol in config.universe.all_symbols():
        pattern = [0.014, -0.008] if symbol == "AAPL" else [0.007, -0.006]
        closes = 50 * np.exp(np.cumsum(np.resize(pattern, n)))
        frame = frame_from_closes(
            closes,
            calendar,
            start=start_for(calendar, sessions[-1], n),
            volumes=[3_000_000 if i % 5 == 4 else 2_000_000 for i in range(n)],
        )
        store_frame(db, symbol, frame, datetime(2024, 7, 10, 22, tzinfo=UTC))
    with db.session() as s:
        for instrument in s.scalars(select(Instrument)):
            instrument.instrument_type = "CS" if instrument.symbol == "AAPL" else "ETF"
            instrument.exchange = "NASDAQ"
        instrument = s.scalar(select(Instrument).where(Instrument.symbol == "AAPL"))
        published = calendar.session(sessions[0]).open + timedelta(minutes=1)
        s.add(
            NewsArticle(
                provider="synthetic-replay",
                provider_id="test-market-note",
                headline="Synthetic replay market note",
                symbols=["AAPL"],
                published_at=published,
                available_at=published,
                ingested_at=published,
            )
        )
        known = calendar.session(calendar.previous_session(sessions[0])).close
        s.add(
            EarningsEvent(
                instrument_id=instrument.id,
                provider="synthetic-replay",
                report_date=date(2024, 6, 1),
                ingested_at=known,
                updated_at=known,
            )
        )
    settings = load_settings(
        _env_file=None,
        environment="test",
        database_url=db.url,
        redis_url=None,
        broker="none",
        jwt_secret="replay-test-token-signing-key-not-a-production-secret",
    )
    return SimpleNamespace(
        db=db,
        trading=trading,
        settings=settings,
        sessions=sessions,
        output=tmp_path / "replay",
    )


def build(h, *, sessions=2):
    return WorkerReplay(
        h.db,
        h.trading,
        h.settings,
        h.sessions[0],
        h.sessions[sessions - 1],
        h.output,
    )


def test_real_worker_replay_runs_every_job_and_preserves_source_isolation(history):
    h = history
    with h.db.session() as s:
        source_bars = s.scalar(select(func.count()).select_from(PriceBar))
    with build(h) as replay:
        result = replay.run()
        assert result["status"] == "passed", result
        assert result["orders"] > 0 and result["final_reconciliation"] == "ok"
        assert result["violations"] == [] and result["unresolved_failures"] == []
        assert result["sessions"] == 2 and result["category"] == "simulated"
        assert result["jobs"]["ingestion"] == result["jobs"]["market_analysis"] == 2
        assert result["jobs"]["daily_report"] == 2
        assert all(result["jobs"][kind] > 0 for kind in ("news", "earnings", "instruments"))
        with replay.db.session() as s:
            snapshots = list(s.scalars(select(SessionWatchlist).order_by(SessionWatchlist.id)))
            assert snapshots[0].details["fallback"]
            assert snapshots[1].scanner_run_id is not None
            assert s.scalar(select(func.count()).select_from(ScannerRun)) == 2
            assert s.scalar(select(func.count()).select_from(Order)) > 0
        assert json.loads((h.output / "result.json").read_text()) == result
        configuration = json.loads((h.output / "config.json").read_text())
        assert document_fingerprint(configuration) == result["config_sha256"]
        assert result["source_config_sha256"] == h.trading.sha256
    with h.db.session() as s:
        assert s.scalar(select(func.count()).select_from(PriceBar)) == source_bars
        assert s.scalar(select(func.count()).select_from(Order)) == 0
        assert s.scalar(select(func.count()).select_from(WorkerRun)) == 0


def test_replay_feeds_hide_incomplete_candles_and_preserve_delayed_availability(history):
    with build(history) as replay:
        day = history.sessions[0]
        close = replay.calendar.session(day).close
        bar = next(
            bar for bar in replay.provider.bars["AAPL"] if replay.calendar.local_date(bar.ts) == day
        )
        late = replace(bar, available_at=close + timedelta(minutes=10))
        replay.provider.bars["AAPL"] = [
            late if existing.ts == bar.ts else existing for existing in replay.provider.bars["AAPL"]
        ]
        replay.clock.set(close - timedelta(seconds=1))
        assert replay.provider.price("AAPL") != bar.close
        replay.clock.set(close + timedelta(minutes=5))
        assert bar.ts not in {
            b.ts
            for b in replay.provider.get_bars(
                "AAPL", Timeframe.DAY_1, bar.ts, replay.clock.now(), Adjustment.ALL
            )
        }
        replay.clock.set(late.available_at)
        result = replay.c.ingestion.ingest_bars(["AAPL"], triggered_by="test")
        assert result.rows_inserted == 1
        with replay.db.session() as s:
            stored = s.scalar(
                select(PriceBar)
                .join(Instrument)
                .where(Instrument.symbol == "AAPL", PriceBar.ts == bar.ts)
            )
            assert stored.available_at == late.available_at


def test_real_worker_hot_settings_preserve_account_stops_and_cycle_configuration(history):
    with build(history) as replay:
        at = replay.calendar.session(history.sessions[0]).open + timedelta(minutes=15)
        replay.step(at)
        broker, original = replay.broker, replay.worker.config_sha256
        assert broker.get_positions()
        frozen = replay.trader.watchlists.snapshot(history.sessions[0])
        changed = replay.runtime.settings.save(
            {"risk": {"max_risk_per_trade_pct": 0.0025, "max_open_positions": 3}},
            0,
            "admin:test",
            "Use tighter paper risk from the next cycle",
        )
        replay.step(at + timedelta(minutes=15))
        assert replay.broker is broker
        assert replay.worker.config.risk.max_risk_per_trade_pct == 0.0025
        assert replay.trader.watchlists.snapshot(history.sessions[0])["id"] == frozen["id"]
        result = replay.run()
        assert result["status"] == "passed", result
        assert result["violations"] == []
        assert result["final_config_sha256"] == changed["config_sha256"] != original
        assert len(result["configuration_versions"]) == 1
        with replay.db.session() as s:
            hashes = set(
                s.scalars(select(WorkerRun.config_sha256).where(WorkerRun.kind == "trading_cycle"))
            )
            assert hashes == {original, changed["config_sha256"]}


def test_paper_reset_flattens_through_risk_and_separates_same_timestamp_runs(history):
    with build(history) as replay:
        day = history.sessions[0]
        at = replay.calendar.session(day).open + timedelta(minutes=15)
        replay.step(at)
        assert replay.broker.get_positions()
        reset = PaperAccountReset(replay.trader, replay.c.reports)
        params = dict(
            operation_id=str(uuid4()),
            expected_run_id=0,
            label="A fresh measured run",
            actor="admin:test",
            reason="Restart the paper validation program",
            confirmation=CONFIRMATION,
        )
        response = reset.run(**params)
        assert response["status"] == "completed"
        assert not replay.broker.get_positions() and not replay.broker.list_orders(status="open")
        with replay.db.session() as s:
            runs = list(s.scalars(select(PaperRun).order_by(PaperRun.id)))
            assert len(runs) == 2 and runs[0].ended_at == at and runs[1].started_at == at
            assert (
                s.scalar(
                    select(func.count())
                    .select_from(Trade)
                    .where(
                        Trade.paper_run_id == runs[0].id,
                        Trade.exit_reason == "paper_reset",
                    )
                )
                > 0
            )
            closed = list(
                s.scalars(
                    select(Order).where(
                        Order.leg == "exit",
                        Order.filled_qty > 0,
                    )
                )
            )
            assert closed and all(o.decision_id is not None for o in closed)
            assert s.get(PaperResetRequest, params["operation_id"]).stage == "completed"
        assert reset.run(**params) == response
        assert replay.trader.autopilot.status()["state"] == "paused"
        assert replay.c.records.trades() == []
        assert replay.c.records.performance()["strategies"] == []
        archived_count = len(replay.c.records.trades(run_id=runs[0].id))
        assert archived_count > 0
        assert replay.c.records.equity() and all(
            point["ts"] == at.isoformat() for point in replay.c.records.equity()
        )
        before = replay.c.reports.get(day, run_id=runs[0].id)
        current = replay.c.reports.generate(day)
        assert before["trades"]["closed"]
        assert current["trades"]["closed"] == current["trades"]["opened"] == []
        assert PeriodReporter(replay.c.reports).build("weekly", day)["trades"]["closed"] == 0
        status = replay.trader.performance.status()
        assert all(not strategy["performance"] for strategy in status["strategies"])
        replay.trader.autopilot.change("running", "admin:test", "Start the new paper run")
        result = replay.trader.run_cycle(at, triggered_by="admin:test")
        assert result.status.value == "succeeded", result.summary()
        assert replay.c.records.trades(), result.summary()
        assert replay.c.records.trades()[0]["paper_run_id"] == runs[1].id
        assert len(replay.c.records.trades(run_id=runs[0].id)) == archived_count


def down_redis_cache():
    from redis.exceptions import ConnectionError

    def unavailable(*args, **kwargs):
        raise ConnectionError("Injected Redis transport loss")

    return RedisCache(client=SimpleNamespace(eval=unavailable, set=unavailable))


@pytest.mark.parametrize("chaos", [False, True])
def test_sixty_sessions_have_no_duplicate_or_unprotected_orders_across_dst_and_holidays(
    history, monkeypatch, chaos
):
    with build(history, sessions=60) as replay:
        get_account, get_bars = replay.broker.get_account, replay.provider.get_bars
        exercised = set()

        def broker_down():
            raise BrokerUnavailableError("simulated", "Injected transport outage")

        def provider_down(*args, **kwargs):
            raise ProviderUnavailableError("replay", "Injected data-provider outage")

        def inject(r, at):
            day = r.calendar.local_date(at)
            if day not in history.sessions[:4]:
                return
            open_at = r.calendar.session(day).open
            if day == history.sessions[0]:
                if at == open_at + timedelta(minutes=15):
                    monkeypatch.setattr(r.broker, "get_account", broker_down)
                    exercised.add("broker")
                elif at == open_at + timedelta(minutes=20):
                    monkeypatch.setattr(r.broker, "get_account", get_account)
            elif day == history.sessions[1]:
                ingest = r.worker.schedule.at(day, "17:00")
                if at == ingest:
                    monkeypatch.setattr(r.provider, "get_bars", provider_down)
                    exercised.add("provider")
                elif at == ingest + timedelta(minutes=5):
                    monkeypatch.setattr(r.provider, "get_bars", get_bars)
            elif day == history.sessions[2]:
                if at == open_at + timedelta(minutes=15):
                    r.worker.leader.cache = down_redis_cache()
                    assert not r.worker.leader.renew()
                    exercised.add("redis")
                elif at == open_at + timedelta(minutes=20):
                    r.worker.leader.cache = r.cache
            elif at == open_at + timedelta(minutes=15):
                r.restart()
                exercised.add("restart")

        result = replay.run(before_tick=inject if chaos else None)
        assert result["sessions"] == 60 and result["status"] == "passed", result
        assert result["orders"] > 0 and result["closed_trades"] > 0
        assert result["violations"] == [] and result["missing_jobs"] == []
        if chaos:
            assert exercised == {"broker", "provider", "redis", "restart"}
            assert len(result["observed_failures"]) == 2
        else:
            assert result["observed_failures"] == []
        assert result["final_reconciliation"] == "ok"
        assert result["jobs"]["trading_cycle"] == 120 + int(chaos)
        assert result["jobs"]["ingestion"] == 60 + int(chaos)
        assert all(
            result["jobs"][kind] == 60
            for kind in (
                "market_analysis",
                "daily_report",
            )
        )
        with replay.db.session() as s:
            watchlists = list(s.scalars(select(SessionWatchlist)))
            assert len(watchlists) == 60
            assert any(entry["scanner_candidate_id"] for row in watchlists for entry in row.entries)
            slots = list(s.scalars(select(WorkerRun.slot).where(WorkerRun.kind == "trading_cycle")))
            assert {slot.hour for slot in slots} == {13, 14, 15}
            days = {replay.calendar.local_date(slot) for slot in slots}
            assert date(2024, 2, 19) not in days and date(2024, 3, 29) not in days


def test_replay_refuses_live_before_creating_records(history, monkeypatch):
    from typer.testing import CliRunner

    from backend import cli

    settings = load_settings(
        _env_file=None,
        environment="test",
        broker="alpaca",
        trading_mode="live",
        live_trading_enabled=True,
        live_trading_confirmation=LIVE_TRADING_CONFIRMATION_PHRASE,
        alpaca_live_api_key_id="synthetic-live-test-id",
        alpaca_live_api_secret_key="synthetic-live-test-secret",
    )
    with pytest.raises(ConfigurationError, match="paper-only"):
        WorkerReplay(
            history.db,
            history.trading,
            settings,
            history.sessions[0],
            history.sessions[1],
            history.output,
        )
    assert not history.output.exists()
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    result = CliRunner().invoke(
        cli.app,
        [
            "replay",
            "--start",
            "2024-01-16",
            "--end",
            "2024-01-17",
            "--output",
            str(history.output),
        ],
    )
    assert result.exit_code == 2 and "paper-only" in result.output
    assert not history.output.exists()


def test_cli_replays_in_isolation_even_with_an_external_broker_and_email_configured(
    history, tmp_path, monkeypatch
):
    import yaml
    from typer.testing import CliRunner

    from backend import cli
    from backend import container as container_module
    from backend.notifications.channels import EmailChannel

    config = tmp_path / "replay.yaml"
    config.write_text(yaml.safe_dump(history.trading.config.model_dump(mode="json")))
    settings = load_settings(
        _env_file=None,
        environment="test",
        database_url=history.db.url,
        redis_url=None,
        trading_config_path=config,
        broker="alpaca",
        alpaca_paper_api_key_id="synthetic-paper-test-id",
        alpaca_paper_api_secret_key="synthetic-paper-test-secret",
        smtp_host="must-not-contact.invalid",
        smtp_from="replay@example.invalid",
        notify_email_to=["operator@example.invalid"],
    )
    monkeypatch.setattr(cli, "get_settings", lambda: settings)

    def forbidden(*args, **kwargs):
        raise AssertionError("Replay must not construct an external broker or deliver email.")

    monkeypatch.setattr(cli, "_container", forbidden)
    monkeypatch.setattr(container_module, "build_broker", forbidden)
    monkeypatch.setattr(EmailChannel, "send", forbidden)
    args = [
        "replay",
        "--start",
        "2024-01-16",
        "--end",
        "2024-01-17",
        "--output",
        str(history.output),
    ]
    result = CliRunner().invoke(cli.app, args)
    assert result.exit_code == 0, result.output
    report = json.loads(result.stdout)
    assert report["status"] == "passed" and report["orders"] > 0
    assert report["category"] == "simulated"
    original = (history.output / "result.json").read_bytes()
    repeat = CliRunner().invoke(cli.app, args)
    assert repeat.exit_code == 2
    assert (history.output / "result.json").read_bytes() == original


@pytest.mark.parametrize(
    ("start", "end"),
    [
        ("invalid", "2024-01-17"),
        ("2024-01-17", "2024-01-16"),
        ("2024-01-13", "2024-01-14"),
    ],
)
def test_cli_refuses_invalid_or_empty_ranges_without_creating_records(
    history, monkeypatch, start, end
):
    from typer.testing import CliRunner

    from backend import cli

    monkeypatch.setattr(cli, "get_settings", lambda: history.settings)
    result = CliRunner().invoke(
        cli.app,
        [
            "replay",
            "--start",
            start,
            "--end",
            end,
            "--output",
            str(history.output),
        ],
    )
    assert result.exit_code == 2
    assert not history.output.exists()


def test_broker_read_outage_pauses_entries_and_clean_reconciliation_recovers(history, monkeypatch):
    with build(history) as replay:
        at = replay.calendar.session(history.sessions[0]).open + timedelta(minutes=15)
        original = replay.broker.get_account

        def unavailable():
            raise BrokerUnavailableError("simulated", "Injected transport outage")

        monkeypatch.setattr(replay.broker, "get_account", unavailable)
        jobs = replay.step(at)
        assert any(job.get("status") == "failed" for job in jobs)
        assert replay.trader.autopilot.entry_block_reason() is not None
        assert replay.broker.submissions == 0
        monkeypatch.setattr(replay.broker, "get_account", original)
        replay.step(at + timedelta(minutes=5))
        assert replay.trader.autopilot.entry_block_reason() is None
        assert replay.broker.submissions > 0
        assert replay.run()["status"] == "passed"


def test_lost_submit_reply_is_reconciled_without_a_duplicate(history):
    with build(history) as replay:
        fired = []

        def timeout(phase, request):
            if phase == "after_submit" and not fired:
                fired.append(request.client_order_id)
                raise BrokerUnavailableError("simulated", "Injected lost submit reply")

        replay.broker.fault = timeout
        result = replay.run()
        assert fired and result["status"] == "passed", result
        assert result["violations"] == [] and result["final_reconciliation"] == "ok"


def test_provider_outage_recovers_via_the_real_bounded_ingestion_retry(history, monkeypatch):
    with build(history) as replay:
        get_bars = replay.provider.get_bars
        failed = []

        def bars(*args, **kwargs):
            now = replay.clock.now()
            local = replay.calendar.local_date(now)
            if local == history.sessions[0]:
                # Bound the outage to the initial ingestion slot, not the retry.
                ingest = replay.worker.schedule.at(local, "17:00")
                if ingest <= now < ingest + timedelta(minutes=5):
                    failed.append(args[0])
                    raise ProviderUnavailableError("replay", "Injected data-provider outage")
            return get_bars(*args, **kwargs)

        monkeypatch.setattr(replay.provider, "get_bars", bars)
        result = replay.run()
        assert failed and result["observed_failures"], result
        assert result["status"] == "passed" and result["unresolved_failures"] == []
        assert result["jobs"]["ingestion"] == 3 and result["jobs"]["market_analysis"] == 2


def test_redis_transport_loss_between_approval_and_submit_fails_closed(history, monkeypatch):
    with build(history) as replay:
        at = replay.calendar.session(history.sessions[0]).open + timedelta(minutes=15)
        decide = replay.c.risk.decide
        approved = []

        def lose_leadership(*args, **kwargs):
            outcome = decide(*args, **kwargs)
            if outcome[1] is not None:
                approved.append(outcome[0]["id"])
                replay.worker.leader.cache = down_redis_cache()
                assert replay.worker.leader.renew() is False
            return outcome

        monkeypatch.setattr(replay.c.risk, "decide", lose_leadership)
        replay.step(at)
        assert approved and not replay.worker.leader.held
        assert replay.broker.submissions == 0
        assert replay.step(at + timedelta(minutes=5))[0]["job"] == "none"
        replay.worker.leader.cache = replay.cache
        monkeypatch.setattr(replay.c.risk, "decide", decide)
        result = replay.run()
        assert result["status"] == "passed" and result["orders"] > 0, result


def _submit_and_wait_for_sigkill(source_url, settings, trading, through, at, writer):
    import signal

    clock, calendar = FixedClock(at), get_calendar()
    source = Database(source_url)
    try:
        provider = ReplayData(source, clock, calendar, trading.config.data.bar_adjustment, through)
    finally:
        source.dispose()
    db, cache = Database(settings.database_url), MemoryCache()
    broker = SimulatedBroker(
        clock=clock,
        calendar=calendar,
        price_of=provider.price,
        starting_cash=settings.simulated_broker_starting_cash,
        state_path=settings.simulated_broker_state_path,
    )

    def wait_after_submit(phase, request):
        if phase == "after_submit":
            writer.send(request.client_order_id)
            signal.pause()

    broker.fault = wait_after_submit
    with AppContainer.build(
        settings,
        trading=trading,
        clock=clock,
        db=db,
        cache=cache,
        registry=ProviderRegistry({provider.name: provider}, {}),
        jobs=JobManager(cache, clock, inline=True),
        broker=broker,
        configure_logs=False,
    ) as c:
        assert c.trader is not None
        TradingWorker(
            db=db,
            trading_config=trading,
            clock=clock,
            calendar=calendar,
            trading=c.trader,
            ingestion=c.ingestion,
            reporter=c.reports,
            leader=LeaderLock(cache),
        ).tick()


def test_sigkill_after_durable_submit_recovers_in_a_new_worker_without_duplicates(history):
    import multiprocessing
    import signal
    import sys

    if sys.platform != "linux":
        pytest.skip("This crash test requires Linux SIGKILL.")
    with build(history) as replay:
        at = replay.calendar.session(history.sessions[0]).open + timedelta(minutes=15)
        context = multiprocessing.get_context("spawn")
        reader, writer = context.Pipe(duplex=False)
        child = context.Process(
            target=_submit_and_wait_for_sigkill,
            args=(
                history.db.url,
                replay.settings,
                replay.trading,
                history.sessions[-1],
                at,
                writer,
            ),
        )
        child.start()
        try:
            assert reader.poll(30), "Worker did not reach the durable submit/crash window."
            client_id = reader.recv()
            child.kill()
            child.join(10)
            assert child.exitcode == -signal.SIGKILL
        finally:
            if child.is_alive():
                child.kill()
                child.join(10)
            reader.close()
            writer.close()
        replay.clock.set(at + timedelta(minutes=6))
        replay.restart()
        replay.step(replay.clock.now())
        assert replay.broker.get_order(client_id).filled_qty > 0
        assert replay.broker.submissions == 1
        assert replay.run()["status"] == "passed"


@pytest.mark.parametrize("control", ["daily_loss", "drawdown", "kill_switch"])
def test_real_worker_halts_and_only_daily_loss_recovers_after_clean_preopen(history, control):
    if control == "drawdown":
        config = history.trading.config
        risk = config.risk.model_copy(
            update={"max_daily_loss_pct": 0.01, "max_drawdown_pct": 0.015}
        )
        history.trading = history.trading.model_copy(
            update={"config": config.model_copy(update={"risk": risk})}
        )
    with build(history) as replay:
        day = history.sessions[0]
        replay.step(replay.calendar.session(day).open + timedelta(minutes=15))
        position = replay.broker.get_positions()[0]
        if control == "kill_switch":
            replay.c.risk.activate_kill_switch("admin:test", "Injected emergency exercise")
        else:
            equity = replay.broker.get_account().equity
            risk = replay.trading.config.risk
            loss = (
                equity
                * 1.25
                * (risk.max_drawdown_pct if control == "drawdown" else risk.max_daily_loss_pct)
            )
            price = position.avg_entry_price - loss / position.qty
            assert price > 0
            replay.provider.bars["AAPL"] = [
                replace(
                    bar,
                    open=price,
                    high=price * 1.01,
                    low=price * 0.99,
                    close=price,
                )
                if replay.calendar.local_date(bar.ts) == day
                else bar
                for bar in replay.provider.bars["AAPL"]
            ]
        replay.step(replay.calendar.session(day).close)
        controls = replay.c.risk.controls()
        assert controls.kill_switch if control == "kill_switch" else controls.halt_reason == control
        next_open = replay.calendar.session(history.sessions[1]).open
        replay.step(next_open - timedelta(minutes=5))
        replay.step(next_open)
        controls = replay.c.risk.controls()
        if control == "daily_loss":
            assert not controls.halted and not controls.kill_switch
            with replay.db.session() as s:
                events = AuditRepository(s).list(action="risk.daily_loss_auto_cleared")
                assert len(events) == 1 and events[0].actor == "system"
        elif control == "drawdown":
            assert controls.halted and controls.halt_reason == "drawdown"
        else:
            assert controls.kill_switch
        assert replay.violations == []


def test_invariant_oracle_detects_a_missing_protective_stop(history):
    with build(history) as replay:
        replay.step(replay.calendar.session(history.sessions[0]).open + timedelta(minutes=15))
        parent = replay.broker.list_orders(status="open")[0]
        stop = next(leg for leg in parent.legs if leg.order_type == "stop")
        replay.broker.cancel_order(stop.broker_order_id)
        replay.check_invariants()
        assert replay.violations[-1]["kind"] == "unprotected_position"


def test_replay_is_inconclusive_when_no_order_path_is_exercised(history):
    with build(history) as replay:
        replay.c.risk.activate_kill_switch(
            "admin:test", "Intentionally prevent order-path coverage"
        )
        result = replay.run()
        assert result["status"] == "inconclusive"
        assert result["orders"] == 0 and result["violations"] == []


def test_success_shaped_job_response_cannot_hide_missing_persisted_jobs(history, monkeypatch):
    with build(history) as replay:
        monkeypatch.setattr(replay.worker, "_report", lambda day, slot: {"status": "succeeded"})
        result = replay.run()
        assert result["status"] == "failed"
        assert result["missing_jobs"] == [
            {"kind": "daily_report", "session_date": day.isoformat()}
            for day in history.sessions[:2]
        ]
