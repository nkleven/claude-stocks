"""Backtester tests on SYNTHETIC price paths with known outcomes.

Nothing here says anything about real-market performance: the paths are
constructed so the correct fills, costs and metrics can be computed by hand.
"""

from __future__ import annotations

import math
import time
from collections.abc import Iterable
from datetime import date

import numpy as np
import pandas as pd
import pytest

from backend.backtesting.benchmarks import buy_and_hold
from backend.backtesting.costs import CostModel
from backend.backtesting.engine import Backtester, EquityPoint, HaltPolicy, Trade
from backend.backtesting.metrics import (
    relative_metrics,
    return_metrics,
    trade_metrics,
)
from backend.backtesting.signals import generate
from backend.backtesting.walkforward import (
    judge,
    make_windows,
    parameter_sets,
    run_walk_forward,
)
from backend.core.calendar import TradingCalendar
from backend.core.config import (
    CostConfig,
    RiskConfig,
    WalkForwardConfig,
    WalkForwardRejection,
)
from backend.core.enums import SignalAction, Timeframe
from backend.core.errors import LookAheadError
from backend.risk.engine import RiskEngine
from backend.strategies.base import Signal, Strategy, StrategyParams
from backend.strategies.context import MarketContext, PointInTimeHistory, SizingLimits
from backend.strategies.library import (
    BreakoutStrategy,
    MomentumStrategy,
    MovingAverageCrossoverStrategy,
)
from tests.fixtures import frame_from_ohlc, random_walk_frame, session_dates

CAL = TradingCalendar()
START = date(2024, 1, 2)
SIMPLE_COSTS = CostConfig(
    commission_per_share=0.01,
    commission_min_per_order=1.0,
    half_spread_bps=5.0,
    slippage_bps=5.0,
    impact_coefficient_bps=0.0,
)  # market orders move the price 10 bps against the trader; no impact


def days(n: int) -> list[date]:
    return session_dates(CAL, START, n)


class Scripted(Strategy):
    """BUY/SELL on given decision dates; levels as fractions of the last close."""

    name = "scripted"
    version = "1"
    description = "test strategy"

    def __init__(
        self,
        buys: Iterable[date] = (),
        sells: Iterable[date] = (),
        stop: float = 0.95,
        target: float = 1.10,
        confidence: dict[str, float] | None = None,
    ):
        super().__init__(StrategyParams())
        self.buys, self.sells = set(buys), set(sells)
        self.stop_frac, self.target_frac = stop, target
        self.confidence = confidence or {}

    @property
    def required_bars(self) -> int:
        return 1

    def planned(self, symbol: str, today: date) -> SignalAction:
        if today in self.buys:
            return SignalAction.BUY
        return SignalAction.SELL if today in self.sells else SignalAction.HOLD

    def evaluate(self, symbol, bars, context):
        today = CAL.local_date(context.as_of)
        action = self.planned(symbol, today)
        close = float(bars["close"].iloc[-1])
        common = dict(
            symbol=symbol,
            strategy=self.name,
            strategy_version=self.version,
            params_hash=self.params_hash,
            timeframe=context.timeframe,
            as_of=context.as_of,
            bar_ts=bars.index[-1].to_pydatetime(),
        )
        if action is SignalAction.BUY:
            return Signal(
                **common,
                action=SignalAction.BUY,
                reason="scripted buy",
                confidence=self.confidence.get(symbol, 0.5),
                entry=close,
                stop=close * self.stop_frac,
                target=close * self.target_frac,
            )
        if action is SignalAction.SELL:
            return Signal(
                **common,
                action=SignalAction.SELL,
                reason="scripted sell",
                confidence=0.5,
                entry=close,
                stop=close * 1.05,
                target=close * 0.9,
            )
        return self.hold(symbol, context, bars, "scripted hold")


class Plan(Scripted):
    """Scripted per symbol: ``{symbol: (buy dates, sell dates)}``."""

    def __init__(self, plan: dict[str, tuple[Iterable[date], Iterable[date]]], **kwargs):
        super().__init__(**kwargs)
        self.plan = {sym: (set(b), set(sl)) for sym, (b, sl) in plan.items()}

    def planned(self, symbol: str, today: date) -> SignalAction:
        buys, sells = self.plan.get(symbol, (set(), set()))
        if today in buys:
            return SignalAction.BUY
        return SignalAction.SELL if today in sells else SignalAction.HOLD


def history(frames: dict[str, pd.DataFrame], benchmark: str | None = None) -> PointInTimeHistory:
    return PointInTimeHistory(
        frames,
        timeframe=Timeframe.DAY_1,
        calendar=CAL,
        sizing=SizingLimits(0.005, 0.10),
        benchmark=benchmark,
    )


def backtester(
    frames: dict[str, pd.DataFrame],
    *,
    costs: CostConfig = SIMPLE_COSTS,
    risk: RiskConfig | None = None,
    capital: float = 100_000.0,
    benchmark: str | None = None,
    halts: HaltPolicy | None = None,
) -> Backtester:
    risk = risk or RiskConfig(min_avg_dollar_volume=0)
    # The aggregate checks added in Phase 10 are tested separately; these tests
    # isolate the limits they name unless they set the new limits explicitly.
    wide = {
        k: v
        for k, v in {"max_portfolio_risk_pct": 0.10, "max_sector_exposure_pct": 1.0}.items()
        if k not in risk.model_fields_set
    }
    risk = risk.model_copy(update=wide)
    return Backtester(
        history=history(frames, benchmark),
        calendar=CAL,
        costs=CostModel(costs),
        risk=RiskEngine(risk),
        initial_capital=capital,
        halts=halts,
    )


def flat(n: int, price: float = 100.0) -> list[tuple[float, float, float, float]]:
    return [(price, price, price, price)] * n


# -- costs -----------------------------------------------------------------------------


class TestCosts:
    def test_market_orders_pay_spread_slippage_impact_and_commission(self):
        model = CostModel(CostConfig())  # defaults: 2 + 3 bps, impact 10 bps x sqrt(q/adv)
        buy = model.market_buy(100.0, 100, adv_shares=1_000_000)
        # impact = 10 * sqrt(100 / 1e6) = 0.1 bps -> 5.1 bps in total
        assert buy.price == pytest.approx(100.051)
        assert buy.commission == 1.0  # max($1, 0.005 x 100 = $0.50)
        assert buy.cost_vs_reference == pytest.approx(5.1)
        sell = model.market_sell(100.0, 100, adv_shares=1_000_000)
        assert sell.price == pytest.approx(99.949)
        assert model.commission(1000, 50.0) == pytest.approx(5.0)
        assert model.commission(0, 50.0) == 0.0

    def test_limit_orders_and_trigger(self):
        model = CostModel(CostConfig())
        fill = model.limit_sell(110.0, 10)
        assert fill.price == 110.0 and fill.cost_vs_reference == 0.0
        assert model.limit_trigger(110.0) == pytest.approx(110.022)

    def test_impact_needs_volume(self):
        with pytest.raises(ValueError, match="volume"):
            CostModel(CostConfig()).impact_bps(100, 0)


# -- known answers -----------------------------------------------------------------------


def test_constant_price_loses_exactly_the_costs():
    d = days(40)
    frames = {"AAA": frame_from_ohlc(flat(40), CAL, start=START)}
    strategy = Scripted(buys=[d[25], d[31]], sells=[d[28], d[34]])
    result = backtester(frames).run(strategy, ["AAA"], d[24:])

    # Trade 1: 100 shares (0.5% risk / $5 stop = 100; 10% cap = 100).
    # Buy 100 x 100.10 + $1, sell 100 x 99.90 - $1  ->  -$22.00
    # Trade 2: equity 99,978 -> 99 shares; buy 99 x 100.10 + $1, sell 99 x 99.90 - $1 -> -$21.80
    assert [t.qty for t in result.trades] == [100, 99]
    assert [t.net_pnl for t in result.trades] == pytest.approx([-22.0, -21.8])
    assert [t.exit_reason for t in result.trades] == ["signal", "signal"]
    assert result.final_equity == pytest.approx(100_000 - 22.0 - 21.8)
    # Marked at the (constant) close, equity never rises above the start.
    assert max(p.equity for p in result.equity) <= 100_000
    assert all(p.cash >= 0 for p in result.equity)


def test_orders_fill_at_the_next_open_never_at_the_signal_close():
    rows = [(100 + k, 101 + k, 99 + k, 100.5 + k) for k in range(30)]
    frames = {"AAA": frame_from_ohlc(rows, CAL, start=START)}
    d = days(30)
    result = backtester(frames).run(Scripted(buys=[d[25]], stop=0.9, target=1.5), ["AAA"], d[24:])
    trade = result.trades[0]
    assert trade.entry_session == d[26]
    assert trade.entry_price == pytest.approx((100 + 26) * 1.001)  # next open + 10 bps
    assert trade.entry_price != pytest.approx(100.5 + 25)  # not the signal's close
    assert trade.exit_reason == "end_of_backtest"
    assert trade.exit_price == pytest.approx((100.5 + 29) * 0.999)


@pytest.mark.parametrize(
    ("day2", "reason", "price"),
    [
        ((100, 101, 94, 96), "stop", 95 * 0.999),  # low reaches the stop
        ((93, 94, 92, 93), "stop_gap", 93 * 0.999),  # opens below the stop: fills at the open
        ((100, 110.06, 99, 105), "target", 110.0),  # trades through target + half-spread
        ((111, 112, 110, 111), "target_gap", 110.0),  # gap above target: no price improvement
        ((100, 111, 94, 100), "stop", 95 * 0.999),  # both touched: stop assumed first
    ],
)
def test_stop_and_target_fills(day2, reason, price):
    rows = [*flat(22), (100, 100, 100, 100), day2, *flat(3)]
    frames = {"AAA": frame_from_ohlc(rows, CAL, start=START)}
    d = days(len(rows))
    result = backtester(frames).run(Scripted(buys=[d[21]]), ["AAA"], d[20:])
    (trade,) = result.trades
    assert trade.entry_session == d[22] and trade.entry_price == pytest.approx(100.1)
    assert trade.exit_session == d[23]
    assert trade.exit_reason == reason
    assert trade.exit_price == pytest.approx(price)


def test_target_needs_to_trade_through_by_the_half_spread():
    rows = [*flat(22), (100, 100, 100, 100), (100, 110.05, 99, 105), *flat(3)]
    d = days(len(rows))
    result = backtester({"AAA": frame_from_ohlc(rows, CAL, start=START)}).run(
        Scripted(buys=[d[21]]), ["AAA"], d[20:]
    )
    assert result.trades[0].exit_reason == "end_of_backtest"  # 110.05 < 110 x 1.0005


def test_stop_is_checked_on_the_entry_day():
    rows = [*flat(22), (100, 101, 94, 96), *flat(3)]
    d = days(len(rows))
    result = backtester({"AAA": frame_from_ohlc(rows, CAL, start=START)}).run(
        Scripted(buys=[d[21]]), ["AAA"], d[20:]
    )
    (trade,) = result.trades
    assert trade.entry_session == trade.exit_session == d[22]
    assert trade.exit_reason == "stop" and trade.bars_held == 0


@pytest.mark.parametrize(
    ("open_", "stat"),
    [
        (94.0, "entry_cancelled_open_at_or_below_stop"),
        (111.0, "entry_cancelled_open_at_or_above_target"),
    ],
)
def test_entry_cancelled_when_open_is_beyond_a_level(open_, stat):
    rows = [*flat(22), (open_, open_, open_, open_), *flat(3)]
    d = days(len(rows))
    result = backtester({"AAA": frame_from_ohlc(rows, CAL, start=START)}).run(
        Scripted(buys=[d[21]]), ["AAA"], d[20:]
    )
    assert result.trades == [] and result.order_stats[stat] == 1


def test_missing_next_bar_cancels_the_entry():
    full = frame_from_ohlc(flat(30), CAL, start=START)
    frame = full.drop(full.index[22])
    d = days(30)
    result = backtester({"AAA": frame}).run(Scripted(buys=[d[21]]), ["AAA"], d[20:])
    assert result.trades == [] and result.order_stats["entry_cancelled_no_bar"] == 1


def test_position_closed_when_data_ends():
    d = days(30)
    frames = {
        "AAA": frame_from_ohlc(flat(25), CAL, start=START),  # e.g. delisted
        "BBB": frame_from_ohlc(flat(30), CAL, start=START),
    }
    result = backtester(frames).run(Scripted(buys=[d[21]]), ["AAA"], d[20:])
    (trade,) = result.trades
    assert trade.exit_reason == "data_ended" and trade.exit_session == d[25]
    assert trade.exit_price == pytest.approx(100 * 0.999)


def test_position_limits_and_priority():
    d = days(30)
    frames = {s: frame_from_ohlc(flat(30), CAL, start=START) for s in ("AAA", "BBB", "CCC")}
    risk = RiskConfig(min_avg_dollar_volume=0, max_open_positions=2)
    strategy = Scripted(buys=[d[21]], confidence={"AAA": 0.2, "BBB": 0.9, "CCC": 0.5})
    result = backtester(frames, risk=risk).run(strategy, ["AAA", "BBB", "CCC"], d[20:])
    assert sorted(t.symbol for t in result.trades) == ["BBB", "CCC"]  # highest confidence
    assert result.order_stats["risk_rejected_open_positions"] == 1


def test_gross_exposure_cap_reduces_size():
    d = days(30)
    frames = {s: frame_from_ohlc(flat(30), CAL, start=START) for s in ("AAA", "BBB")}
    risk = RiskConfig(
        min_avg_dollar_volume=0,
        max_risk_per_trade_pct=0.02,
        max_daily_loss_pct=0.05,
        max_position_pct=0.5,
        max_gross_exposure_pct=0.55,
        max_correlated_exposure_pct=1.0,
    )
    # Stop 2% below: risk sizing alone would buy 1,000 shares; the 50% position cap
    # allows 500 ($50,000). The second symbol only fits in the 5% of gross exposure left
    # (the first order is still pending at the decision, and pending orders count).
    strategy = Scripted(buys=[d[21]], stop=0.98, confidence={"AAA": 0.9, "BBB": 0.1})
    result = backtester(frames, risk=risk).run(strategy, ["AAA", "BBB"], d[20:])
    assert {t.symbol: t.qty for t in result.trades} == {"AAA": 500, "BBB": 50}
    assert result.order_stats["risk_reduced_by_gross_exposure"] == 1
    full = risk.model_copy(update={"max_gross_exposure_pct": 0.5})
    result = backtester(frames, risk=full).run(strategy, ["AAA", "BBB"], d[20:])
    assert [t.symbol for t in result.trades] == ["AAA"]
    assert result.order_stats["risk_rejected_gross_exposure"] == 1


def test_sell_without_position_and_buy_while_holding_are_ignored():
    d = days(30)
    frames = {"AAA": frame_from_ohlc(flat(30), CAL, start=START)}
    result = backtester(frames).run(Scripted(buys=[d[21], d[22]], sells=[d[20]]), ["AAA"], d[20:])
    assert len(result.trades) == 1
    assert result.order_stats["sell_ignored_no_position"] == 1
    assert result.order_stats["risk_rejected_duplicate_order"] == 1


# -- risk limits and halts in backtests ---------------------------------------------------

HALT_RISK = RiskConfig(
    min_avg_dollar_volume=0,
    max_risk_per_trade_pct=0.02,
    max_daily_loss_pct=0.05,
    max_drawdown_pct=0.10,
    max_position_pct=0.45,
    max_gross_exposure_pct=1.0,
    max_correlated_exposure_pct=1.0,
)


def gap_frames(gap_to: float, n: int = 30) -> dict[str, pd.DataFrame]:
    """AAA gaps down at the open of session 23; BBB and CCC stay at 100."""
    gapped = [*flat(23), *flat(n - 23, gap_to)]
    return {
        "AAA": frame_from_ohlc(gapped, CAL, start=START),
        "BBB": frame_from_ohlc(flat(n), CAL, start=START),
        "CCC": frame_from_ohlc(flat(n), CAL, start=START),
    }


@pytest.mark.parametrize("reset", ["next_session", "never"])
def test_daily_loss_halts_new_entries_but_not_exits(reset):
    d = days(30)
    # Buy AAA and BBB (450 shares each: the 45% position cap). AAA gaps from 100 to 88
    # through its stop: -12.2% on 45% of equity is a ~5.5% day, past the 5% limit.
    plan = Plan(
        {
            "AAA": ([d[21]], []),
            "BBB": ([d[21]], [d[23]]),  # exit requested on the day of the halt
            "CCC": ([d[23], d[24]], []),  # entries requested on and after that day
        },
        stop=0.96,
    )
    halts = HaltPolicy(daily_loss_reset=reset)
    result = backtester(gap_frames(88.0), risk=HALT_RISK, halts=halts).run(
        plan, ["AAA", "BBB", "CCC"], d[20:]
    )
    by_symbol = {t.symbol: t for t in result.trades}
    assert by_symbol["AAA"].exit_reason == "stop_gap" and by_symbol["AAA"].qty == 450
    # The exit went through while trading was halted.
    assert by_symbol["BBB"].exit_reason == "signal" and by_symbol["BBB"].exit_session == d[24]
    assert result.order_stats["halt_daily_loss"] == 1
    assert result.risk_events[0]["event"] == "halt"
    assert result.risk_events[0]["reason"] == "daily_loss"
    assert result.risk_events[0]["session"] == d[23].isoformat()
    loss = 1 - result.risk_events[0]["equity"] / result.risk_events[0]["reference"]
    assert 0.05 <= loss < 0.06
    if reset == "next_session":
        # The limit applies per session: the next session starts from the new close.
        assert result.order_stats["risk_rejected_trading_halt"] == 1
        assert by_symbol["CCC"].entry_session == d[25]
        assert [e["event"] for e in result.risk_events] == ["halt", "reset"]
    else:
        assert result.order_stats["risk_rejected_trading_halt"] == 2
        assert "CCC" not in by_symbol
        assert [e["event"] for e in result.risk_events] == ["halt"]
    assert any("halted new entries" in w for w in result.warnings)


@pytest.mark.parametrize("reset", ["never", "next_session"])
def test_drawdown_halt_needs_a_reset(reset):
    d = days(30)
    risk = HALT_RISK.model_copy(update={"max_position_pct": 0.5})
    # 500 shares; a gap from 100 to 75 costs ~12.6% of equity: past the 10% drawdown.
    plan = Plan({"AAA": ([d[21]], []), "CCC": ([d[23], d[24], d[25]], [])}, stop=0.96)
    halts = HaltPolicy(drawdown_reset=reset)
    result = backtester(gap_frames(75.0), risk=risk, halts=halts).run(plan, ["AAA", "CCC"], d[20:])
    assert result.order_stats["halt_drawdown"] == 1
    assert "halt_daily_loss" not in result.order_stats  # one halt, the more severe reason
    by_symbol = {t.symbol: t for t in result.trades}
    if reset == "never":
        assert "CCC" not in by_symbol
        assert result.order_stats["risk_rejected_trading_halt"] == 3
        assert result.order_stats["decisions_while_halted"] >= 3
    else:
        # Reset at the next session with the peak re-based to that equity, so the
        # loss already taken does not immediately halt trading again.
        assert by_symbol["CCC"].entry_session == d[25]
        assert result.order_stats["risk_rejected_trading_halt"] == 1
        reset_event = result.risk_events[1]
        assert reset_event == {"session": d[24].isoformat(), "event": "reset", "reason": "drawdown"}


def test_risk_limits_bind_in_backtests():
    """The live limits apply unchanged: here the participation cap (1% of ADV)."""
    d = days(30)
    thin = {"AAA": frame_from_ohlc(flat(30), CAL, start=START, volume=5_000.0)}
    result = backtester(thin).run(Scripted(buys=[d[21]]), ["AAA"], d[20:])
    (trade,) = result.trades
    assert trade.qty == 50  # 1% of 5,000 shares, not the 100 risk sizing allows
    assert result.order_stats["risk_reduced_by_participation"] == 1


def test_correlation_returns_skip_missing_bars():
    """A return across a missing bar is unknown, not a two-session return."""
    from backend.backtesting.engine import _Market

    rows = [(100.0 + k,) * 4 for k in range(10)]
    full = frame_from_ohlc(rows, CAL, start=START)
    frame = full.drop(full.index[5])
    d = days(10)
    market = _Market(history({"AAA": frame}), CAL, 3)
    series = market.return_series("AAA", market.return_dates(d[7], 4))
    assert math.isnan(series[1]) and math.isnan(series[2])  # d[5] missing, d[6] after the gap
    assert series[0] == pytest.approx(104 / 103 - 1)
    assert series[3] == pytest.approx(107 / 106 - 1)


def test_halt_policy_from_config():
    from backend.core.config import BacktestConfig

    policy = HaltPolicy.from_config(BacktestConfig())
    assert (policy.daily_loss_reset, policy.drawdown_reset) == ("next_session", "never")
    custom = HaltPolicy.from_config(
        BacktestConfig(daily_loss_halt_reset="never", drawdown_halt_reset="next_session")
    )
    assert (custom.daily_loss_reset, custom.drawdown_reset) == ("never", "next_session")


def test_invalid_session_lists_are_rejected():
    frames = {"AAA": frame_from_ohlc(flat(30), CAL, start=START)}
    bt = backtester(frames)
    d = days(30)
    with pytest.raises(ValueError, match="two sessions"):
        bt.run(Scripted(), ["AAA"], d[:1])
    with pytest.raises(ValueError, match="trading sessions"):
        bt.run(Scripted(), ["AAA"], [date(2024, 1, 6), date(2024, 1, 8)])
    with pytest.raises(ValueError, match="increasing"):
        bt.run(Scripted(), ["AAA"], [d[3], d[2]])


# -- determinism and look-ahead ------------------------------------------------------------


@pytest.fixture(scope="module")
def walks():
    frames = {
        f"W{i}": random_walk_frame(
            CAL, 420, seed=i, start=date(2022, 1, 3), drift=0.0006 * (i % 3 - 1)
        )
        for i in range(6)
    }
    for f in frames.values():
        f["volume"] *= 30  # liquid enough for the default dollar-volume floor
    return frames


def sessions_of(frame: pd.DataFrame, start: int) -> list[date]:
    return [CAL.local_date(ts.to_pydatetime()) for ts in frame.index[start:]]


def test_results_are_deterministic(walks):
    bt = backtester(walks, costs=CostConfig(), risk=RiskConfig())
    sessions = sessions_of(walks["W0"], 260)
    a = bt.run(BreakoutStrategy(), list(walks), sessions)
    b = bt.run(BreakoutStrategy(), list(walks), sessions)
    assert a.trades == b.trades and a.equity == b.equity and a.trades


def test_parallel_signal_generation_matches_in_process(walks):
    h = history(walks)
    times = [CAL.session(d).close for d in sessions_of(walks["W0"], 300)[:-1]]
    one = generate(BreakoutStrategy(), h, list(walks), times, workers=1)
    two = generate(BreakoutStrategy(), h, list(walks), times, workers=2)
    assert {t: d.signals for t, d in one.items()} == {t: d.signals for t, d in two.items()}


class Oracle(Strategy):
    """Tries to buy when tomorrow's close is higher. Through the context it can only
    ever see bars available at the decision time, so 'tomorrow' is always missing."""

    name = "oracle"
    version = "1"
    description = "look-ahead attempt"

    @property
    def required_bars(self) -> int:
        return 2

    def evaluate(self, symbol, bars, context):
        tomorrow = bars["close"].shift(-1).iloc[-1]
        today = float(bars["close"].iloc[-1])
        if pd.notna(tomorrow) and tomorrow > today:
            return Signal(
                symbol=symbol,
                strategy=self.name,
                strategy_version=self.version,
                params_hash=self.params_hash,
                timeframe=context.timeframe,
                as_of=context.as_of,
                bar_ts=bars.index[-1].to_pydatetime(),
                action=SignalAction.BUY,
                reason="peeked",
                confidence=1.0,
                entry=today,
                stop=today * 0.9,
                target=today * 1.5,
            )
        return self.hold(symbol, context, bars, "tomorrow is not visible")


def test_a_strategy_cannot_see_the_future_through_the_context(walks):
    bt = backtester(walks)
    result = bt.run(Oracle(), list(walks), sessions_of(walks["W0"], 260))
    stats = result.signal_stats
    assert stats["by_action"]["buy"] == 0 and result.trades == []
    assert stats["errors"] == 0 and stats["by_action"]["hold"] == stats["decisions"] * len(walks)


def test_a_leaking_history_is_refused_by_the_context(walks, monkeypatch):
    """If slicing ever handed a strategy one bar too many, the context would refuse it."""
    bt = backtester(walks)
    original = PointInTimeHistory.available_rows
    monkeypatch.setattr(
        PointInTimeHistory, "available_rows", lambda self, s, t: original(self, s, t) + 1
    )
    with pytest.raises(LookAheadError):
        bt.run(Oracle(), list(walks), sessions_of(walks["W0"], 260))


class Inspector(Strategy):
    """Searches everything reachable from the context for data after the decision time."""

    name = "inspector"
    version = "1"
    description = "look-ahead audit"
    checked = 0

    @property
    def required_bars(self) -> int:
        return 1

    def evaluate(self, symbol, bars, context):
        cutoff = pd.Timestamp(context.as_of)
        for value in vars(context).values():
            assert not isinstance(value, PointInTimeHistory)
            frames = value.values() if isinstance(value, dict) else [value]
            for frame in frames:
                if isinstance(frame, pd.DataFrame) and len(frame):
                    assert frame.index.max() <= cutoff
                    assert pd.to_datetime(frame["available_at"], utc=True).max() <= cutoff
                    Inspector.checked += 1
        assert len(context.bars("NOT_IN_UNIVERSE")) == 0
        return self.hold(symbol, context, bars, "inspected")


def test_nothing_reachable_from_the_context_is_later_than_the_decision_time(walks):
    Inspector.checked = 0
    backtester(walks).run(Inspector(), list(walks), sessions_of(walks["W0"], 380))
    assert Inspector.checked > 1000


def test_history_handles_non_nanosecond_timestamps():
    frame = frame_from_ohlc(flat(10), CAL, start=START)
    frame["available_at"] = pd.DatetimeIndex(frame["available_at"]).as_unit("us")
    h = history({"AAA": frame})
    d = days(10)
    assert h.available_rows("AAA", CAL.session(d[4]).close) == 5
    ctx = h.context(CAL.session(d[4]).close, ["AAA"], limit=3)
    assert len(ctx.bars("AAA")) == 3


def test_backtest_context_matches_live_context_construction(walks):
    """The window a strategy sees in a backtest equals the one live generation builds."""
    as_of = CAL.session(sessions_of(walks["W0"], 300)[0]).close
    strategy = MomentumStrategy()
    from_history = MarketContext.from_history(
        walks,
        as_of,
        limit=strategy.lookback_bars,
        timeframe=Timeframe.DAY_1,
        symbols=list(walks),
        calendar=CAL,
        sizing=SizingLimits(0.005, 0.10),
    )
    fast = history(walks).context(as_of, list(walks), limit=strategy.lookback_bars)
    for s in walks:
        pd.testing.assert_frame_equal(fast.bars(s), from_history.bars(s))
    assert strategy.run(fast).signals == strategy.run(from_history).signals


# -- metrics -------------------------------------------------------------------------------


def test_return_metrics_known_values():
    m = return_metrics(100.0, [110.0, 99.0, 108.9])
    r = np.array([0.1, -0.1, 0.1])
    sd = math.sqrt(((0.1 - 1 / 30) ** 2 * 2 + (-0.1 - 1 / 30) ** 2) / 2)
    assert m["total_return"] == pytest.approx(0.089)
    assert m["max_drawdown"] == pytest.approx(0.1)  # 110 -> 99
    assert m["max_drawdown_sessions"] == 2
    assert m["volatility"] == pytest.approx(sd * math.sqrt(252))
    assert m["sharpe"] == pytest.approx((1 / 30) / sd * math.sqrt(252))
    downside = math.sqrt(0.01 / 3)
    assert m["sortino"] == pytest.approx((1 / 30) / downside * math.sqrt(252))
    assert m["cagr"] == pytest.approx(1.089 ** (252 / 3) - 1)
    assert r.mean() == pytest.approx(1 / 30)


def test_return_metrics_flat_and_one_year():
    m = return_metrics(100.0, [100.0] * 10)
    assert m["total_return"] == 0 and m["volatility"] == 0 and m["max_drawdown"] == 0
    assert m["sharpe"] is None and m["sortino"] is None and m["cagr"] == 0
    year = return_metrics(100.0, list(np.linspace(100, 110, 253)[1:]))
    assert year["cagr"] == pytest.approx(0.10)  # 252 sessions = one year


def test_risk_free_rate_lowers_sharpe():
    values = list(100 * np.cumprod(1 + np.tile([0.002, -0.001], 100)))
    assert return_metrics(100.0, values, 0.05)["sharpe"] < return_metrics(100.0, values)["sharpe"]


def trade(net: float, ret: float, bars: int = 3) -> Trade:
    d = date(2024, 1, 2)
    return Trade(
        "AAA",
        10,
        pd.Timestamp("2024-01-02", tz="UTC").to_pydatetime(),
        d,
        100.0,
        95.0,
        110.0,
        d,
        100.0,
        "signal",
        net + 2.0,
        2.0,
        0.5,
        net,
        ret,
        bars,
        0.5,
        "x",
    )


def test_trade_metrics_known_values():
    m = trade_metrics([trade(30, 0.03), trade(-10, -0.01), trade(-20, -0.02), trade(40, 0.04)])
    assert m["trades"] == 4 and m["wins"] == 2 and m["win_rate"] == 0.5
    assert m["profit_factor"] == pytest.approx(70 / 30)
    assert m["avg_win"] == 35 and m["avg_loss"] == -15 and m["expectancy"] == 10
    assert m["best_trade_return"] == 0.04 and m["worst_trade_return"] == -0.02
    assert m["total_commission"] == 8.0
    empty = trade_metrics([])
    assert empty["trades"] == 0 and empty["win_rate"] is None and empty["profit_factor"] is None
    assert trade_metrics([trade(5, 0.005)])["profit_factor"] is None  # no losses


def test_relative_metrics():
    pts = [EquityPoint(date(2024, 1, 2 + i), v, v, 0, 0) for i, v in enumerate([101, 103, 102])]
    bench = [
        EquityPoint(p.session, v, v, 0, 0) for p, v in zip(pts, [100.5, 101.5, 101], strict=True)
    ]
    m = relative_metrics(100, pts, 100, bench)
    assert m["excess_return"] == pytest.approx(0.02 - 0.01)
    assert m["beta"] > 0 and -1 <= m["correlation"] <= 1
    with pytest.raises(ValueError):
        relative_metrics(100, pts, 100, bench[:2])


def test_buy_and_hold_on_a_constant_price_loses_only_costs():
    d = days(40)
    bt = backtester({"AAA": frame_from_ohlc(flat(40), CAL, start=START)})
    result = buy_and_hold(bt, "AAA", ["AAA", "MISSING"], d[25:])
    assert result.symbols == ["AAA"] and result.excluded == ["MISSING"]
    # 998 shares fit: 998 x 100.10 + $9.98 <= $100,000; sold at 99.90 less $9.98.
    expected = 100_000 - (998 * 100.1 + 9.98) + (998 * 99.9 - 9.98)
    assert result.equity[-1].equity == pytest.approx(expected)
    assert all(p.equity <= 100_000 for p in result.equity)
    assert buy_and_hold(bt, "none", ["MISSING"], d[25:]) is None


# -- walk-forward ----------------------------------------------------------------------------


def test_windows_roll_forward_by_the_test_length():
    sessions = days(100)
    windows = make_windows(sessions, train=40, test=20)
    assert len(windows) == 3
    assert [(w.train[0], w.test[0], w.test[-1]) for w in windows] == [
        (sessions[0], sessions[40], sessions[59]),
        (sessions[20], sessions[60], sessions[79]),
        (sessions[40], sessions[80], sessions[99]),
    ]
    assert all(len(w.train) == 40 and len(w.test) == 20 for w in windows)
    assert make_windows(sessions, 90, 20) == []


def test_parameter_sets_map_values_to_the_right_names():
    valid, invalid = parameter_sets(
        MovingAverageCrossoverStrategy, {"stop_atr": 3.0}, {"slow": [30, 50], "fast": [10, 40]}, 24
    )
    got = [(s.params.fast, s.params.slow, s.params.stop_atr) for s in valid]
    assert got == [(10, 30, 3.0), (10, 50, 3.0), (40, 50, 3.0)]
    assert invalid == [{"params": {"fast": 40, "slow": 30}, "error": invalid[0]["error"]}]
    single, _ = parameter_sets(MovingAverageCrossoverStrategy, {}, None, 24)
    assert len(single) == 1


def test_parameter_set_limits():
    with pytest.raises(ValueError, match="exceed"):
        parameter_sets(BreakoutStrategy, {}, {"channel": list(range(5, 30))}, 24)
    with pytest.raises(ValueError, match="empty"):
        parameter_sets(BreakoutStrategy, {}, {"channel": []}, 24)
    with pytest.raises(ValueError, match="no valid"):
        parameter_sets(BreakoutStrategy, {}, {"nonexistent": [1]}, 24)


def test_huge_grid_is_refused_without_enumerating_it():
    grid = {f"p{i}": list(range(1000)) for i in range(6)}  # 10^18 combinations
    started = time.perf_counter()
    with pytest.raises(ValueError, match="1000000000000000000 parameter combinations exceed"):
        parameter_sets(BreakoutStrategy, {}, grid, 24)
    assert time.perf_counter() - started < 1.0


def test_rejection_rules():
    rules = WalkForwardRejection(
        min_oos_trades=30, min_oos_sharpe=0.0, max_sharpe_degradation=0.5, max_oos_drawdown_pct=0.2
    )
    good = {"trades": 40, "sharpe": 1.0, "max_drawdown": 0.1}
    assert judge(good, 1.5, rules) == ("not_rejected", [])
    verdict, reasons = judge({"trades": 5, "sharpe": -0.2, "max_drawdown": 0.3}, 2.0, rules)
    assert verdict == "rejected" and len(reasons) == 4
    assert any("too few" in r for r in reasons)
    assert any("degraded" in r for r in reasons)
    assert judge({"trades": 40, "sharpe": 0.7, "max_drawdown": 0.1}, 1.5, rules)[0] == "rejected"
    assert judge({"trades": 40, "sharpe": None, "max_drawdown": 0}, None, rules)[0] == "rejected"


def test_walk_forward_end_to_end(walks):
    bt = backtester(walks, costs=CostConfig(), risk=RiskConfig())
    sessions = sessions_of(walks["W0"], 230)  # 190 sessions
    config = WalkForwardConfig(train_sessions=60, test_sessions=40, min_train_trades=1)
    strategies, _ = parameter_sets(BreakoutStrategy, {}, {"channel": [10, 20]}, 24)
    result = run_walk_forward(bt, strategies, list(walks), sessions, config)
    assert len(result.windows) == 3  # test windows start at sessions 60, 100, 140
    assert result.trials == 2 * 3
    assert len(result.oos_equity) == 3 * 40
    assert result.uncovered_sessions == 190 - (60 + 3 * 40)
    assert result.verdict in ("rejected", "not_rejected")
    assert [w.test_start for w in result.windows] == [sessions[60], sessions[100], sessions[140]]
    for w in result.windows:
        eligible = [c for c in w.candidates if c["eligible"]]
        if eligible:
            best = max(eligible, key=lambda c: c["sharpe"])
            assert w.selected["params_hash"] == best["params_hash"]
    # The stitched curve compounds window by window: each window restarts from the
    # initial capital, and its growth multiplies the previous windows' result.
    growth = 1.0
    for k, w in enumerate(result.windows):
        growth *= w.test_metrics["final_equity"] / bt.initial_capital
        assert result.oos_equity[(k + 1) * 40 - 1].equity == pytest.approx(
            bt.initial_capital * growth
        )
    assert result.oos_metrics["final_equity"] == pytest.approx(bt.initial_capital * growth)
    again = run_walk_forward(bt, strategies, list(walks), sessions, config)
    assert again.oos_equity == result.oos_equity and again.verdict == result.verdict


def test_walk_forward_needs_enough_sessions(walks):
    bt = backtester(walks)
    with pytest.raises(ValueError, match="at least"):
        run_walk_forward(
            bt,
            [BreakoutStrategy()],
            list(walks),
            sessions_of(walks["W0"], 400),
            WalkForwardConfig(train_sessions=60, test_sessions=40),
        )
