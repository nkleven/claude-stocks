"""Signal generation end to end against the database (SYNTHETIC bars only)."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from backend.core.config import DEFAULT_TRADING_CONFIG, StrategyEntry, load_trading_config
from backend.core.enums import RunStatus, SignalAction
from backend.core.errors import LockNotAcquiredError
from backend.database.models import SignalRecord
from backend.database.repositories.market import InstrumentRepository
from backend.database.repositories.signals import SignalRepository, StrategyRunRepository
from backend.database.repositories.system import AuditRepository
from backend.strategies.registry import build_strategies
from backend.strategies.service import SignalService
from tests.fixtures import frame_from_closes, start_for, store_frame

END = date(2024, 7, 10)
SYMBOLS = ["AAPL", "MSFT", "JPM", "XOM", "CVX", "KO"]


def alternating(n, up, down, start=100.0):
    out = [start]
    for i in range(1, n):
        out.append(out[-1] * (1 + (up if i % 2 else down)))
    return out


PATHS = {
    "SPY": alternating(300, 0.004, -0.003),
    "AAPL": alternating(300, 0.012, -0.006),  # strong uptrend
    "MSFT": alternating(300, -0.012, 0.006),  # strong downtrend
    "JPM": alternating(300, 0.01, -0.01),  # flat
    "XOM": alternating(300, 0.007, -0.005),
    "CVX": alternating(300, 0.003, -0.004),
    "KO": alternating(300, 0.006, -0.006),
}


@pytest.fixture
def loaded():
    return load_trading_config(DEFAULT_TRADING_CONFIG)


@pytest.fixture
def seeded(db, calendar, clock):
    start = start_for(calendar, END, 300)
    for symbol, closes in PATHS.items():
        store_frame(db, symbol, frame_from_closes(closes, calendar, start=start), clock.now())
    return db


@pytest.fixture
def service(seeded, loaded, clock, calendar, cache):
    strategies = build_strategies(loaded.config.strategies)
    return SignalService(seeded, loaded, strategies, clock, calendar, cache)


def count_signals(db) -> int:
    with db.session() as s:
        return s.scalar(select(func.count()).select_from(SignalRecord))


def test_generate_stores_signals_run_and_audit(service, seeded, loaded):
    result = service.generate(symbols=SYMBOLS, triggered_by="tester")
    assert result.status is RunStatus.SUCCEEDED, result.errors
    assert len(result.signals) == 8 * len(SYMBOLS)
    assert result.inserted == 48 and count_signals(seeded) == 48

    by_key = {(s.strategy, s.symbol): s for s in result.signals}
    assert by_key[("momentum", "AAPL")].action is SignalAction.BUY
    assert by_key[("momentum", "MSFT")].action is SignalAction.SELL
    assert by_key[("trend_following", "AAPL")].action is SignalAction.BUY
    assert by_key[("momentum", "JPM")].action is SignalAction.HOLD

    with seeded.session() as s:
        run = StrategyRunRepository(s).get(result.run_id)
        assert run.status == "succeeded" and run.signals_inserted == 48
        assert run.config_sha256 == loaded.sha256
        assert {st["name"] for st in run.strategies} == {
            "momentum",
            "trend_following",
            "ma_crossover",
            "breakout",
            "mean_reversion",
            "relative_strength",
            "pullback",
            "volume",
        }
        stored = SignalRepository(s).list(symbol="AAPL", strategy="momentum")
        assert len(stored) == 1
        rec = stored[0]
        assert rec.action == "buy" and rec.stop_price < rec.entry_price < rec.target_price
        assert rec.reason.startswith("BUY (momentum)")
        assert rec.confidence_kind == "uncalibrated"
        assert rec.params_hash == by_key[("momentum", "AAPL")].params_hash
        events = AuditRepository(s).list(action="signals.generated")
        assert len(events) == 1 and events[0].actor == "tester"
        assert events[0].details["trading_config_sha256"] == loaded.sha256


def test_rerun_keeps_first_recorded_signals(service, seeded):
    first = service.generate(symbols=SYMBOLS)
    second = service.generate(as_of=first.as_of, symbols=SYMBOLS)
    assert second.inserted == 0 and count_signals(seeded) == 48
    with seeded.session() as s:
        assert len(StrategyRunRepository(s).list()) == 2


def test_session_date_only_uses_bars_available_at_that_close(service, calendar):
    # 2024-07-03 is an early close (13:00 ET); later bars are stored but must not be used.
    result = service.generate(session_date=date(2024, 7, 3), symbols=SYMBOLS)
    assert result.as_of == calendar.session(date(2024, 7, 3)).close
    assert {s.bar_ts for s in result.signals} == {calendar.daily_bar_timestamp(date(2024, 7, 3))}
    # One minute before that close, the 07-03 bar does not exist yet.
    early = service.generate(as_of=result.as_of - timedelta(minutes=1), symbols=SYMBOLS)
    assert {s.bar_ts for s in early.signals} == {calendar.daily_bar_timestamp(date(2024, 7, 2))}


def test_input_validation(service, clock):
    with pytest.raises(ValueError, match="future"):
        service.generate(as_of=clock.now() + timedelta(minutes=1))
    with pytest.raises(ValueError, match="not a trading session"):
        service.generate(session_date=date(2024, 7, 4))
    with pytest.raises(ValueError, match="not closed yet"):
        service.generate(session_date=date(2024, 7, 11))
    with pytest.raises(ValueError, match="not enabled: nope"):
        service.generate(strategies=["nope"])
    with pytest.raises(ValueError, match="either"):
        service.generate(as_of=clock.now(), session_date=date(2024, 7, 9))
    with pytest.raises(ValueError, match="UTC offset"):
        service.generate(as_of=datetime(2024, 7, 9, 20, 0))


def test_unknown_instruments_and_strategy_subset(service):
    result = service.generate(symbols=["AAPL", "ZZZZ"], strategies=["momentum", "breakout"])
    assert result.status is RunStatus.PARTIAL
    assert {(e["symbol"], e["error"]) for e in result.errors} == {
        ("ZZZZ", "unknown instrument: ingest its data first")
    }
    assert sorted({s.strategy for s in result.signals}) == ["breakout", "momentum"]
    assert {s.symbol for s in result.signals} == {"AAPL"}


def test_a_crashing_strategy_does_not_stop_the_others(service, monkeypatch):
    broken = next(s for s in service.strategies if s.name == "volume")

    def boom(context):
        raise RuntimeError("bug")

    monkeypatch.setattr(broken, "run", boom)
    result = service.generate(symbols=SYMBOLS)
    assert result.status is RunStatus.PARTIAL
    assert result.errors == [{"strategy": "volume", "symbol": None, "error": "RuntimeError: bug"}]
    assert len(result.signals) == 7 * len(SYMBOLS)


def test_failure_is_recorded_and_raised(service, seeded, monkeypatch):
    def broken_context(*args, **kwargs):
        raise RuntimeError("database went away")

    monkeypatch.setattr(service, "build_context", broken_context)
    with pytest.raises(RuntimeError):
        service.generate(symbols=SYMBOLS)
    with seeded.session() as s:
        run = StrategyRunRepository(s).list()[0]
        assert run.status == "failed" and "database went away" in run.error
        assert AuditRepository(s).list(action="signals.failed")


def test_concurrent_generation_is_locked(service, cache, clock):
    as_of = clock.now()
    with cache.lock(f"signals:1Day:{as_of.isoformat()}", ttl_seconds=60):
        with pytest.raises(LockNotAcquiredError):
            service.generate(as_of=as_of, symbols=SYMBOLS)


def test_stale_data_gives_hold(service, calendar, clock, seeded):
    # Only data up to 07-10 is stored; a decision a week later must not act on it.
    later_clock_now = datetime(2024, 7, 17, 22, 0, tzinfo=UTC)
    service.clock = type(clock)(later_clock_now)
    result = service.generate(symbols=["AAPL"], strategies=["momentum"])
    assert result.signals[0].action is SignalAction.HOLD
    assert "stale data" in result.signals[0].reason


def test_database_rejects_invalid_signals(seeded, clock):
    now = clock.now()
    with seeded.session() as s:
        run = StrategyRunRepository(s).start(
            as_of=now,
            timeframe="1Day",
            adjustment="all",
            strategies=[],
            symbols=[],
            benchmark=None,
            config_sha256="x",
            triggered_by="t",
            now=now,
        )
        run_id = run.id
        inst_id = InstrumentRepository(s).get("AAPL").id
    base = dict(
        run_id=run_id,
        instrument_id=inst_id,
        strategy="t",
        strategy_version="1",
        params_hash="h",
        timeframe="1Day",
        as_of=now,
        bar_ts=now - timedelta(hours=1),
        confidence=0.5,
        confidence_kind="uncalibrated",
        indicators={},
        reason="r",
        created_at=now,
    )
    bad_rows = [
        dict(action="buy", entry_price=100, stop_price=101, target_price=110),  # stop above
        dict(action="sell", entry_price=100, stop_price=99, target_price=90),  # stop below
        dict(action="buy", entry_price=100, stop_price=None, target_price=110),  # no stop
        dict(action="hold", entry_price=100, stop_price=None, target_price=None),
        dict(action="buy", entry_price=100, stop_price=95, target_price=110, confidence=2.0),
        dict(action="buy", entry_price=100, stop_price=95, target_price=110,
             bar_ts=now + timedelta(hours=1)),
    ]  # fmt: skip
    for i, row in enumerate(bad_rows):
        with pytest.raises(IntegrityError), seeded.session() as s:
            s.add(SignalRecord(**{**base, "params_hash": f"h{i}", **row}))
            s.flush()


def test_indicator_snapshot(service, calendar):
    snap = service.indicator_snapshot("aapl")
    assert snap["symbol"] == "AAPL" and snap["benchmark"] == "SPY"
    assert snap["bar_ts"] == calendar.daily_bar_timestamp(END).isoformat()
    assert snap["values"]["sma_200"] is not None and snap["values"]["relative_strength_63"] > 0
    earlier = service.indicator_snapshot("AAPL", calendar.session(date(2024, 7, 1)).close)
    assert earlier["bar_ts"] == calendar.daily_bar_timestamp(date(2024, 7, 1)).isoformat()
    with pytest.raises(LookupError):
        service.indicator_snapshot("ZZZZ")


def test_strategy_catalog_lists_disabled_strategies(seeded, loaded, clock, calendar, cache):
    entries = dict(loaded.config.strategies)
    entries["volume"] = StrategyEntry(enabled=False)
    config = loaded.config.model_copy(update={"strategies": entries})
    trading = loaded.model_copy(update={"config": config})
    svc = SignalService(
        seeded, trading, build_strategies(config.strategies), clock, calendar, cache
    )
    catalog = {c["name"]: c["enabled"] for c in svc.strategy_catalog()}
    assert catalog["volume"] is False and catalog["momentum"] is True
    with pytest.raises(ValueError, match="not enabled: volume"):
        svc.generate(strategies=["volume"])
