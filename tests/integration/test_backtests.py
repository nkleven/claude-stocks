"""Backtest service end to end against the database (SYNTHETIC bars only).

These tests check that results are computed from stored bars, persisted with
their provenance, costs and assumptions, and reproducible. The synthetic paths
say nothing about how any strategy performs on real markets.
"""

from __future__ import annotations

from datetime import date

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from backend.backtesting.report import SYNTHETIC_WARNING
from backend.backtesting.service import BacktestService
from backend.backtesting.signals import evaluate
from backend.core.config import DEFAULT_TRADING_CONFIG, load_trading_config
from backend.database.models import Backtest, BacktestTrade
from backend.database.repositories.backtests import BacktestRepository
from backend.database.repositories.system import AuditRepository
from backend.strategies.registry import build_strategies
from backend.strategies.service import SignalService
from tests.fixtures import random_walk_frame, start_for, store_frame

END = date(2024, 7, 10)  # the clock fixture's session
SYMBOLS = ["AAPL", "MSFT", "JPM", "XOM", "CVX", "KO"]
START = date(2024, 1, 2)


@pytest.fixture
def loaded():
    return load_trading_config(DEFAULT_TRADING_CONFIG)


@pytest.fixture
def seeded(db, calendar, clock):
    start = start_for(calendar, END, 520)
    for i, symbol in enumerate(["SPY", *SYMBOLS]):
        frame = random_walk_frame(
            calendar, 520, seed=10 + i, start=start, drift=0.0005 * (i % 3 - 1)
        )
        frame["volume"] *= 40  # above the default minimum dollar volume
        store_frame(db, symbol, frame, clock.now())
    return db


@pytest.fixture
def service(seeded, loaded, clock, calendar):
    return BacktestService(seeded, loaded, clock, calendar)


def test_backtest_is_stored_with_provenance_costs_and_assumptions(service, seeded):
    plan = service.plan_backtest(strategy="breakout", start=START, end=END, symbols=SYMBOLS)
    result = service.execute(plan, "tester")
    (summary,) = result.backtests
    assert result.run_id == summary["id"] and summary["status"] == "succeeded"
    assert summary["synthetic_data"] is True

    with seeded.session() as s:
        row = BacktestRepository(s).get(result.run_id)
        assert row.status == "succeeded" and row.kind == "single" and row.error is None
        assert row.start_date == START and row.end_date == END
        data = row.data
        assert data["synthetic_data"] is True and data["providers"] == {
            "synthetic-test": data["bars"]
        }
        assert len(data["fingerprint_sha256"]) == 64
        assert data["symbols_with_data"] == SYMBOLS and data["benchmark"] == "SPY"
        assert data["first_session"] == "2024-01-02" and data["last_session"] == "2024-07-10"
        assert row.assumptions[0] == SYNTHETIC_WARNING
        assert any("next session's open" in a for a in row.assumptions)
        assert any("survivorship" in a for a in row.assumptions)
        assert row.costs["half_spread_bps"] == 2.0 and "model" in row.costs
        assert row.config_sha256 == service.trading.sha256
        assert len(row.equity_curve) == data["sessions"]
        assert row.equity_curve[0][0] == "2024-01-02"
        m = row.metrics
        assert m["trades"] == BacktestRepository(s).count_trades(row.id)
        assert m["final_equity"] == pytest.approx(row.equity_curve[-1][1])
        assert set(row.benchmarks) == {"SPY", "equal_weight_universe"}
        assert row.benchmarks["SPY"]["available"] is True
        assert m["vs_benchmark"]["excess_return"] == pytest.approx(
            m["total_return"] - row.benchmarks["SPY"]["total_return"]
        )
        assert row.signal_stats["decisions"] == data["sessions"] - 1
        events = AuditRepository(s).list(action="backtest.completed")
        assert [str(e.entity_id) for e in events] == [str(row.id)]


def test_results_are_reproducible(service, seeded):
    a = service.execute(
        service.plan_backtest(strategy="momentum", start=START, end=END, symbols=SYMBOLS), "t"
    )
    b = service.execute(
        service.plan_backtest(strategy="momentum", start=START, end=END, symbols=SYMBOLS), "t"
    )
    with seeded.session() as s:
        repo = BacktestRepository(s)
        ra, rb = repo.get(a.run_id), repo.get(b.run_id)
        assert ra.id != rb.id
        assert ra.metrics == rb.metrics and ra.equity_curve == rb.equity_curve
        assert ra.data["fingerprint_sha256"] == rb.data["fingerprint_sha256"]
        ta = [(t.symbol, t.entry_session, t.net_pnl) for t in repo.trades(ra.id)]
        tb = [(t.symbol, t.entry_session, t.net_pnl) for t in repo.trades(rb.id)]
        assert ta == tb


def test_backtest_signals_equal_live_signals(service, seeded, loaded, clock, calendar, cache):
    """The backtest replays the live code path: same window, same inputs, same signals."""
    live_service = SignalService(
        seeded,
        loaded,
        build_strategies(loaded.config.strategies, include_disabled=True),
        clock,
        calendar,
        cache,
    )
    for name in ("momentum", "mean_reversion", "relative_strength"):
        strategy = service.build_strategy(name)
        sessions = service.resolve_sessions(START, END)
        history, tradable, _ = service.load_history(SYMBOLS, sessions, strategy.lookback_bars)
        for day in (date(2024, 3, 15), date(2024, 7, 10)):
            replayed = evaluate(strategy, history, tradable, calendar.session(day).close)
            live = live_service.generate(
                session_date=day, symbols=SYMBOLS, strategies=[name], triggered_by="t"
            )
            assert {s.symbol: s for s in live.signals} == replayed.signals, (name, day)


def test_walk_forward_is_stored_with_verdict_windows_and_trials(service, seeded):
    plan = service.plan_walk_forward(
        strategy="breakout",
        start=START,
        end=END,
        symbols=SYMBOLS,
        param_grid={"channel": [10, 20]},
        train_sessions=60,
        test_sessions=20,
    )
    result = service.execute(plan, "tester")
    (summary,) = result.backtests
    assert summary["verdict"] in ("rejected", "not_rejected") and summary["trials"] == 2 * 3
    with seeded.session() as s:
        row = BacktestRepository(s).get(result.run_id)
        assert row.kind == "walk_forward" and row.verdict == summary["verdict"]
        assert row.param_grid == {"channel": [10, 20]} and row.trials == 6
        assert len(row.windows) == 3  # 128 sessions: windows start at 0, 20, 40
        assert row.metrics["sample"] == "out_of_sample"
        assert len(row.equity_curve) == 3 * 20
        assert row.data["out_of_sample_start"] == row.windows[0]["test_start"]
        assert any("do not fill a whole test window" in w for w in row.warnings)
        windows = {t.window for t in BacktestRepository(s).trades(row.id)}
        assert windows <= {0, 1, 2}
        if row.verdict == "rejected":
            assert row.verdict_reasons


def test_compare_groups_backtests(service, seeded):
    plan = service.plan_compare(
        start=date(2024, 4, 1), end=END, strategies=["breakout", "volume"], symbols=SYMBOLS
    )
    result = service.execute(plan, "tester")
    assert result.run_id is None and result.group_id
    assert [b["strategy"] for b in result.backtests] == ["breakout", "volume"]
    with seeded.session() as s:
        rows = BacktestRepository(s).list(group_id=result.group_id)
        assert sorted(r.strategy for r in rows) == ["breakout", "volume"]
        assert all(r.status == "succeeded" for r in rows)


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"strategy": "nope"}, "unknown strategy"),
        ({"end": date(2024, 7, 11)}, "after the last completed session"),
        ({"start": END, "end": START}, "before start"),
        ({"start": END, "end": END}, "at least two"),
        ({"params": {"lookback": 1}}, "invalid parameters"),
        ({"params": {"surprise": 1}}, "invalid parameters"),
        ({"initial_capital": 0}, "positive"),
    ],
)
def test_plan_validation(service, kwargs, message):
    args = {"strategy": "momentum", "start": START, "end": END, "symbols": SYMBOLS, **kwargs}
    with pytest.raises(ValueError, match=message):
        service.plan_backtest(**args)


def test_validation_messages_do_not_echo_parameter_values(service):
    with pytest.raises(ValueError) as info:
        service.plan_backtest(
            strategy="momentum", start=START, end=END, params={"lookback": "s3cr3t"}
        )
    assert "s3cr3t" not in str(info.value)


def test_walk_forward_plan_validation(service):
    with pytest.raises(ValueError, match="at least"):
        service.plan_walk_forward(strategy="breakout", start=date(2024, 6, 3), end=END)
    with pytest.raises(ValueError, match="exceed"):
        service.plan_walk_forward(
            strategy="breakout",
            start=START,
            end=END,
            param_grid={"channel": list(range(5, 40))},
            train_sessions=60,
            test_sessions=20,
        )
    with pytest.raises(ValueError, match="walk-forward settings"):
        service.plan_walk_forward(strategy="breakout", start=START, end=END, train_sessions=5)


def test_missing_data_fails_cleanly_and_is_recorded(service, seeded):
    plan = service.plan_backtest(strategy="momentum", start=START, end=END, symbols=["ZZZZ"])
    with pytest.raises(ValueError, match="no stored bars"):
        service.execute(plan, "tester")
    with seeded.session() as s:
        (row,) = BacktestRepository(s).list()
        assert row.status == "failed" and "no stored bars" in row.error
        assert AuditRepository(s).list(action="backtest.failed")


def test_partially_missing_symbols_are_reported(service, seeded):
    plan = service.plan_backtest(
        strategy="breakout", start=START, end=END, symbols=["AAPL", "ZZZZ"]
    )
    result = service.execute(plan, "tester")
    with seeded.session() as s:
        row = BacktestRepository(s).get(result.run_id)
        assert row.data["symbols_without_data"] == ["ZZZZ"]
        assert any("ZZZZ" in w for w in row.warnings)


def test_non_synthetic_provenance_has_no_synthetic_warning(db, loaded, clock, calendar):
    # Synthetic numbers labelled as CSV-imported, only to test how provenance is reported.
    start = start_for(calendar, END, 320)
    for i, symbol in enumerate(["SPY", "AAPL"]):
        frame = random_walk_frame(calendar, 320, seed=i, start=start)
        frame["volume"] *= 40
        store_frame(db, symbol, frame, clock.now(), provider="csv")
    svc = BacktestService(db, loaded, clock, calendar)
    result = svc.execute(
        svc.plan_backtest(strategy="breakout", start=START, end=END, symbols=["AAPL"]), "t"
    )
    with db.session() as s:
        row = BacktestRepository(s).get(result.run_id)
        assert row.data["synthetic_data"] is False and row.data["providers"] == {
            "csv": row.data["bars"]
        }
        assert SYNTHETIC_WARNING not in row.assumptions


def test_database_rejects_invalid_backtest_rows(service, seeded, clock):
    plan = service.plan_backtest(strategy="breakout", start=START, end=END, symbols=SYMBOLS)
    backtest_id = service._start(plan, plan.strategies[0], "single", "t", None)
    bad_rows = [
        {"verdict": "great"},
        {"kind": "magic"},
        {"initial_capital": 0},
    ]
    for values in bad_rows:
        with pytest.raises(IntegrityError), seeded.session() as s:
            row = s.get(Backtest, backtest_id)
            for k, v in values.items():
                setattr(row, k, v)
            s.flush()
    with pytest.raises(IntegrityError), seeded.session() as s:
        s.add(
            BacktestTrade(
                backtest_id=backtest_id,
                symbol="AAPL",
                side="long",
                qty=0,
                entry_decision_at=clock.now(),
                entry_session=END,
                entry_price=100,
                stop_price=95,
                target_price=110,
                exit_session=END,
                exit_price=101,
                exit_reason="signal",
                gross_pnl=0,
                commission=0,
                slippage_cost=0,
                net_pnl=0,
                return_pct=0,
                bars_held=0,
                confidence=0.5,
                entry_reason="x",
            )
        )
        s.flush()
    with seeded.session() as s:
        assert s.scalar(select(func.count()).select_from(BacktestTrade)) == 0


def test_regime_and_exit_policy_are_applied_and_recorded(service, seeded):
    plan = service.plan_backtest(strategy="breakout", start=START, end=END, symbols=SYMBOLS)
    result = service.execute(plan, "tester")
    with seeded.session() as s:
        row = BacktestRepository(s).get(result.run_id)
        regime = row.data["regime_policy"]
        assert regime["applied"] is True
        assert sum(regime["sessions_by_regime"].values()) == row.data["sessions"]
        assert row.data["exit_policy"]["max_holding_sessions"] == 10
        assert any("Exit policy on completed daily bars" in a for a in row.assumptions)
        assert any("Open risk across positions" in a for a in row.assumptions)
        reasons = {t.exit_reason for t in BacktestRepository(s).trades(row.id)}
        assert reasons <= {
            "stop",
            "stop_gap",
            "target",
            "target_gap",
            "signal",
            "end_of_backtest",
            "data_ended",
            "time_exit",
            "trend_invalidation",
            "regime_exit",
            "earnings_exit",
        }


def test_regime_always_without_index_data_blocks_entries(db, calendar, clock, loaded):
    start = start_for(calendar, END, 520)
    for i, symbol in enumerate(SYMBOLS):
        frame = random_walk_frame(calendar, 520, seed=10 + i, start=start)
        frame["volume"] *= 40
        store_frame(db, symbol, frame, clock.now())
    cfg = loaded.config.model_copy(
        update={
            "backtest": loaded.config.backtest.model_copy(update={"apply_regime_policy": "always"})
        }
    )
    svc = BacktestService(db, loaded.model_copy(update={"config": cfg}), clock, calendar)
    plan = svc.plan_backtest(strategy="breakout", start=START, end=END, symbols=SYMBOLS)
    result = svc.execute(plan, "tester")
    with db.session() as s:
        row = BacktestRepository(s).get(result.run_id)
        assert row.metrics["trades"] == 0
        assert set(row.data["regime_policy"]["sessions_by_regime"]) == {"unknown"}
