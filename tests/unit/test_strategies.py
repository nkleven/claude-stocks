"""Signal model, point-in-time context and strategy tests.

All price paths are SYNTHETIC test inputs constructed to trigger (or not trigger)
specific rules. They say nothing about how any strategy performs on real data.
"""

from __future__ import annotations

import dataclasses
import math
from datetime import UTC, date, datetime, timedelta

import numpy as np
import pandas as pd
import pytest
from pydantic import ValidationError

from backend.core.calendar import TradingCalendar
from backend.core.config import StrategyEntry
from backend.core.enums import ConfidenceKind, SignalAction, Timeframe
from backend.core.errors import ConfigurationError, LookAheadError
from backend.core.sizing import risk_based_position_pct, risk_based_quantity
from backend.strategies import indicators as ind
from backend.strategies.base import Signal, Strategy, StrategyParams
from backend.strategies.context import MarketContext, SizingLimits
from backend.strategies.registry import STRATEGY_CLASSES, build_strategies
from tests.fixtures import frame_from_closes, random_walk_frame

CAL = TradingCalendar()
SIZING = SizingLimits(risk_per_trade_pct=0.005, max_position_pct=0.10)


def alternating(n: int, up: float, down: float, start: float = 100.0) -> list[float]:
    """Closes alternating between a +up and a +down (negative) daily change."""
    out = [start]
    for i in range(1, n):
        out.append(out[-1] * (1 + (up if i % 2 else down)))
    return out


def context(frames, *, symbols=None, benchmark=None, as_of=None, timeframe=Timeframe.DAY_1):
    if as_of is None:
        as_of = max(f["available_at"].iloc[-1] for f in frames.values())
    return MarketContext(
        as_of=as_of,
        timeframe=timeframe,
        frames=frames,
        symbols=symbols or [s for s in frames if s != benchmark],
        calendar=CAL,
        sizing=SIZING,
        benchmark=benchmark,
    )


def one(strategy: Strategy, frame: pd.DataFrame, **kw) -> Signal:
    out = strategy.run(context({"X": frame}, **kw))
    assert out.errors == {}
    assert len(out.signals) == 1
    return out.signals[0]


UP = frame_from_closes(alternating(260, 0.012, -0.006), CAL)
DOWN = frame_from_closes(alternating(260, -0.012, 0.006), CAL)
FLAT = frame_from_closes(alternating(260, 0.01, -0.01), CAL)


# -- signal model ------------------------------------------------------------------

NOW = datetime(2024, 7, 10, 20, 0, tzinfo=UTC)
BASE = dict(
    symbol="AAPL",
    strategy="t",
    strategy_version="1",
    params_hash="h",
    timeframe=Timeframe.DAY_1,
    as_of=NOW,
    bar_ts=NOW - timedelta(hours=20),
)


class TestSignal:
    def test_valid_buy_and_derived_values(self):
        sig = Signal(**BASE, action=SignalAction.BUY, reason="r", entry=100, stop=95, target=110)
        assert sig.risk_per_share == 5 and sig.risk_reward == 2
        assert sig.confidence_kind is ConfidenceKind.UNCALIBRATED
        assert sig.to_dict()["risk_reward"] == 2

    @pytest.mark.parametrize(
        ("action", "entry", "stop", "target"),
        [
            (SignalAction.BUY, 100, 101, 110),  # stop above entry
            (SignalAction.BUY, 100, 95, 99),  # target below entry
            (SignalAction.SELL, 100, 99, 90),  # stop below entry
            (SignalAction.SELL, 100, 105, 101),  # target above entry
            (SignalAction.BUY, 100, None, 110),  # no stop
            (SignalAction.BUY, 100, -1, 110),  # negative stop
            (SignalAction.BUY, float("nan"), 95, 110),
        ],
    )
    def test_stop_must_be_on_the_correct_side(self, action, entry, stop, target):
        with pytest.raises(ValueError):
            Signal(**BASE, action=action, reason="r", entry=entry, stop=stop, target=target)

    def test_other_invariants(self):
        with pytest.raises(ValueError, match="reason"):
            Signal(**BASE, action=SignalAction.HOLD, reason="  ")
        with pytest.raises(ValueError, match="HOLD"):
            Signal(**BASE, action=SignalAction.HOLD, reason="r", entry=1.0)
        with pytest.raises(ValueError, match="confidence"):
            Signal(**BASE, action=SignalAction.HOLD, reason="r", confidence=1.5)
        with pytest.raises(ValueError, match="not finite"):
            Signal(**BASE, action=SignalAction.HOLD, reason="r", indicators={"x": math.nan})
        with pytest.raises(ValueError, match="later than"):
            Signal(**{**BASE, "bar_ts": NOW + timedelta(days=1)}, action="hold", reason="r")
        with pytest.raises(ValueError, match="timezone"):
            Signal(**{**BASE, "as_of": datetime(2024, 7, 10)}, action="hold", reason="r")


def test_sizing_helpers():
    # 0.5% risk, stop 5% away -> 10% position; capped at max position.
    assert risk_based_position_pct(100, 95, 0.005, 0.20) == pytest.approx(0.10)
    assert risk_based_position_pct(100, 99, 0.005, 0.10) == pytest.approx(0.10)
    assert risk_based_quantity(100_000, 100, 95, 0.005, 0.20) == 100  # 500 risk / 5 per share
    assert risk_based_quantity(100_000, 100, 99.9, 0.005, 0.10) == 100  # value cap: 10k / 100
    assert risk_based_quantity(0, 100, 95, 0.005, 0.1) == 0
    with pytest.raises(ValueError):
        risk_based_position_pct(100, 100, 0.005, 0.1)


# -- context -----------------------------------------------------------------------


class TestContext:
    def test_rejects_rows_not_yet_available(self):
        f = UP.iloc[:50]
        as_of = f["available_at"].iloc[-2]  # one bar too many
        with pytest.raises(LookAheadError, match="not available until"):
            context({"X": f}, as_of=as_of)

    def test_from_history_slices_by_availability(self):
        as_of = UP["available_at"].iloc[99] + timedelta(minutes=1)
        ctx = MarketContext.from_history(
            {"X": UP},
            as_of,
            timeframe=Timeframe.DAY_1,
            symbols=["X"],
            calendar=CAL,
            sizing=SIZING,
        )
        assert len(ctx.bars("X")) == 100
        # Exactly at a session close the bar of that session is available.
        ctx2 = MarketContext.from_history(
            {"X": UP},
            UP["available_at"].iloc[99],
            timeframe=Timeframe.DAY_1,
            symbols=["X"],
            calendar=CAL,
            sizing=SIZING,
        )
        assert len(ctx2.bars("X")) == 100

    def test_bars_returns_a_copy(self):
        ctx = context({"X": UP.iloc[:30]})
        copy = ctx.bars("X")
        copy["close"] = 0.0
        assert (ctx.bars("X")["close"] > 0).all()
        assert len(ctx.bars("MISSING")) == 0

    def test_freshness(self):
        f = UP.iloc[:30]
        assert not context({"X": f}).freshness("X").is_stale
        later = f["available_at"].iloc[-1] + timedelta(days=7)
        assert context({"X": f}, as_of=later).freshness("X").is_stale

    def test_requires_sorted_unique_bars_and_aware_time(self):
        with pytest.raises(ValueError, match="sorted"):
            context({"X": UP.iloc[:30].iloc[::-1]}, as_of=UP["available_at"].iloc[40])
        with pytest.raises(ValueError, match="timezone"):
            context({"X": UP.iloc[:30]}, as_of=datetime(2024, 1, 1))


# -- strategies --------------------------------------------------------------------


def make(name: str, **params) -> Strategy:
    return STRATEGY_CLASSES[name](params)


class TestMomentum:
    def test_buy_sell_hold(self):
        s = make("momentum")
        buy, sell, hold = one(s, UP), one(s, DOWN), one(s, FLAT)
        assert buy.action is SignalAction.BUY and "momentum" in buy.reason
        assert sell.action is SignalAction.SELL
        assert hold.action is SignalAction.HOLD and "Unmet for long" in hold.reason
        assert buy.indicators["momentum"] > 0.10
        assert buy.stop == pytest.approx(buy.entry - 2.5 * buy.indicators["atr"])
        assert buy.risk_reward == pytest.approx(2.0)

    def test_overbought_blocks_buy(self):
        rising = frame_from_closes([100 * 1.004**i for i in range(260)], CAL)  # RSI = 100
        sig = one(make("momentum"), rising)
        assert sig.action is SignalAction.HOLD and "RSI 100.0 below 75" in sig.reason

    def test_insufficient_history_and_stale_data(self):
        s = make("momentum")
        short = one(s, UP.iloc[:150])
        assert short.action is SignalAction.HOLD
        assert "insufficient history: 150 bars, need 200" in short.reason
        late = UP["available_at"].iloc[-1] + timedelta(days=10)
        stale = one(s, UP, as_of=late)
        assert stale.action is SignalAction.HOLD and "stale data" in stale.reason


def test_trend_following():
    s = make("trend_following")
    assert one(s, UP).action is SignalAction.BUY
    assert one(s, DOWN).action is SignalAction.SELL
    flat = one(s, FLAT)
    assert flat.action is SignalAction.HOLD and "uptrend" in flat.reason
    assert one(s, UP).stop == pytest.approx(one(s, UP).entry - 3 * one(s, UP).indicators["atr"])


class TestCrossover:
    @staticmethod
    def frame_and_cross():
        closes = [100 * 0.995**i for i in range(60)]
        for _ in range(60):
            closes.append(closes[-1] * 1.01)
        f = frame_from_closes(closes, CAL)
        crosses = ind.crossover(ind.sma(f["close"], 20), ind.sma(f["close"], 50))
        return f, int(np.flatnonzero(crosses.to_numpy())[0])

    def test_signal_only_on_the_crossing_bar(self):
        f, i = self.frame_and_cross()
        s = make("ma_crossover")
        assert one(s, f.iloc[: i + 1]).action is SignalAction.BUY
        assert one(s, f.iloc[:i]).action is SignalAction.HOLD
        assert one(s, f.iloc[: i + 2]).action is SignalAction.HOLD

    def test_crossunder_and_volume_filter(self):
        closes = [100 * 1.005**i for i in range(60)]
        for _ in range(60):
            closes.append(closes[-1] * 0.99)
        f = frame_from_closes(closes, CAL)
        i = int(np.flatnonzero(ind.crossunder(ind.sma(f["close"], 20), ind.sma(f["close"], 50)))[0])
        assert one(make("ma_crossover"), f.iloc[: i + 1]).action is SignalAction.SELL
        filtered = one(make("ma_crossover", min_relative_volume=1.5), f.iloc[: i + 1])
        assert filtered.action is SignalAction.HOLD and "relative volume" in filtered.reason

    def test_ema_variant(self):
        assert make("ma_crossover", average="ema").describe()["params"]["average"] == "ema"


class TestBreakout:
    BASE = [100 + (1 if i % 2 else -1) for i in range(40)]
    VOLS = [1e6] * 40

    def frame(self, last_close, last_volume=3e6):
        return frame_from_closes([*self.BASE, last_close], CAL, volumes=[*self.VOLS, last_volume])

    def test_breakout_and_breakdown(self):
        s = make("breakout")
        buy = one(s, self.frame(103))
        assert buy.action is SignalAction.BUY
        assert buy.indicators["channel_high_20"] == pytest.approx(101 * 1.005)
        assert one(s, self.frame(97)).action is SignalAction.SELL

    def test_filters(self):
        s = make("breakout")
        extended = one(s, self.frame(110))
        assert extended.action is SignalAction.HOLD and "ATR beyond" in extended.reason
        quiet = one(s, self.frame(103, last_volume=1e6))
        assert quiet.action is SignalAction.HOLD and "relative volume 1.00" in quiet.reason


class TestMeanReversion:
    def test_pullback_in_uptrend_targets_the_mean(self):
        closes = alternating(250, 0.006, -0.002)
        for _ in range(5):
            closes.append(closes[-1] * 0.97)
        sig = one(make("mean_reversion"), frame_from_closes(closes, CAL))
        assert sig.action is SignalAction.BUY
        assert sig.target == pytest.approx(sig.indicators["bollinger_middle"])
        assert sig.risk_reward >= 1.0

    def test_rally_in_downtrend_sells(self):
        closes = alternating(250, -0.006, 0.002)
        for _ in range(5):
            closes.append(closes[-1] * 1.03)
        assert one(make("mean_reversion"), frame_from_closes(closes, CAL)).action == "sell"

    def test_low_reward_risk_is_rejected(self):
        closes = alternating(250, 0.006, -0.002)
        for _ in range(5):
            closes.append(closes[-1] * 0.97)
        sig = one(make("mean_reversion", min_reward_risk=5.0), frame_from_closes(closes, CAL))
        assert sig.action is SignalAction.HOLD and "reward/risk" in sig.reason


def test_volume_strategy():
    up = alternating(60, 0.008, -0.004)
    up.append(up[-1] * 1.02)
    down = alternating(60, -0.008, 0.004)
    down.append(down[-1] * 0.98)
    vols = [1e6] * 60 + [3e6]
    s = make("volume")
    assert one(s, frame_from_closes(up, CAL, volumes=vols)).action is SignalAction.BUY
    assert one(s, frame_from_closes(down, CAL, volumes=vols)).action is SignalAction.SELL
    quiet = one(s, frame_from_closes(up, CAL))
    assert quiet.action is SignalAction.HOLD


class TestRelativeStrength:
    @staticmethod
    def universe():
        frames = {"BENCH": frame_from_closes(alternating(100, 0.0015, -0.0005), CAL)}
        for i, drift in enumerate([0.006, 0.004, 0.002, -0.002, -0.004, -0.006]):
            frames[f"S{i}"] = frame_from_closes(alternating(100, drift + 0.003, drift - 0.003), CAL)
        return frames

    def test_ranks_universe(self):
        s = make("relative_strength", top_n=2, bottom_n=2)
        out = s.run(context(self.universe(), benchmark="BENCH"))
        actions = {sig.symbol: sig.action.value for sig in out.signals}
        assert actions == {
            "S0": "buy",
            "S1": "buy",
            "S2": "hold",
            "S3": "hold",
            "S4": "sell",
            "S5": "sell",
        }
        by_symbol = {sig.symbol: sig for sig in out.signals}
        assert by_symbol["S0"].indicators["rank"] == 1
        assert "rank 3/6" in by_symbol["S2"].reason

    def test_needs_benchmark_and_enough_symbols(self):
        frames = self.universe()
        out = make("relative_strength").run(context(frames, symbols=["S0", "S1"]))
        assert all(sig.reason == "no benchmark configured" for sig in out.signals)
        frames["BENCH"] = frames["BENCH"].iloc[:-3]
        out = make("relative_strength").run(context(frames, benchmark="BENCH"))
        assert all("stale" in sig.reason for sig in out.signals)
        small = {k: v for k, v in self.universe().items() if k in ("BENCH", "S0", "S1")}
        out = make("relative_strength").run(context(small, benchmark="BENCH"))
        assert all("need 5" in sig.reason for sig in out.signals)


# -- cross-cutting -----------------------------------------------------------------


def all_strategies() -> list[Strategy]:
    return build_strategies({name: StrategyEntry() for name in STRATEGY_CLASSES})


@pytest.fixture(scope="module")
def walks():
    frames = {
        f"W{seed}": random_walk_frame(CAL, 420, seed=seed, drift=0.0004 * (seed % 5 - 2))
        for seed in range(8)
    }
    frames["BENCH"] = random_walk_frame(CAL, 420, seed=99)
    return frames


def history_context(frames, as_of):
    return MarketContext.from_history(
        frames,
        as_of,
        timeframe=Timeframe.DAY_1,
        symbols=[s for s in frames if s != "BENCH"],
        calendar=CAL,
        sizing=SIZING,
        benchmark="BENCH",
    )


def test_every_signal_satisfies_invariants(walks):
    """Over many synthetic paths and decision dates, every actionable signal has a
    stop on the correct side, a reason, bounded confidence and size, and never uses
    a bar from after its decision time."""
    index = walks["BENCH"].index
    actionable = 0
    for i in range(210, 420, 7):
        as_of = walks["BENCH"]["available_at"].iloc[i]
        ctx = history_context(walks, as_of)
        for strategy in all_strategies():
            out = strategy.run(ctx)
            assert out.errors == {}, (strategy.name, out.errors)
            assert len(out.signals) == len(ctx.symbols)
            for sig in out.signals:
                assert sig.reason.strip()
                assert sig.bar_ts <= as_of and sig.bar_ts == index[i]
                assert 0 <= sig.confidence <= 1
                if sig.action is SignalAction.BUY:
                    assert sig.stop < sig.entry < sig.target
                elif sig.action is SignalAction.SELL:
                    assert sig.target < sig.entry < sig.stop
                if sig.is_actionable:
                    actionable += 1
                    assert 0 < sig.suggested_position_pct <= SIZING.max_position_pct
                    loss_at_stop = sig.suggested_position_pct * sig.risk_per_share / sig.entry
                    assert loss_at_stop <= SIZING.risk_per_trade_pct + 1e-12
    assert actionable > 0  # the sweep exercised entry signals, not only HOLDs


def test_future_bars_never_change_past_signals(walks):
    """Signals at a decision time are identical whether the history ends there or
    continues for another 100 bars."""
    for i in (230, 300, 319):
        as_of = walks["BENCH"]["available_at"].iloc[i]
        truncated = {s: f.iloc[: i + 1] for s, f in walks.items()}
        extended = {s: f.iloc[: i + 101] for s, f in walks.items()}
        for strategy in all_strategies():
            a = [x.to_dict() for x in strategy.run(history_context(truncated, as_of)).signals]
            b = [x.to_dict() for x in strategy.run(history_context(extended, as_of)).signals]
            assert a == b, strategy.name


def test_signals_are_deterministic(walks):
    as_of = walks["BENCH"]["available_at"].iloc[400]
    first = [
        s.to_dict()
        for st in all_strategies()
        for s in st.run(history_context(walks, as_of)).signals
    ]
    again = [
        s.to_dict()
        for st in all_strategies()
        for s in st.run(history_context(walks, as_of)).signals
    ]
    assert first == again


def test_one_failing_symbol_does_not_stop_the_others():
    class Fragile(Strategy):
        name = "fragile"
        version = "1"
        description = "test"

        @property
        def required_bars(self) -> int:
            return 1

        def evaluate(self, symbol, bars, context):
            if symbol == "BAD":
                raise RuntimeError("boom")
            return self.hold(symbol, context, bars, "ok")

    out = Fragile().run(context({"GOOD": UP.iloc[:30], "BAD": UP.iloc[:30]}))
    assert [s.symbol for s in out.signals] == ["GOOD"]
    assert out.errors == {"BAD": "RuntimeError: boom"}


def test_unsupported_timeframe_is_reported():
    ctx = context({"X": UP.iloc[:30]}, timeframe=Timeframe.MIN_5)
    out = make("breakout").run(ctx)
    assert out.signals == [] and "does not support 5Min" in out.errors["X"]


class TestParamsAndRegistry:
    def test_params_hash_tracks_parameters_and_version(self):
        a, b = make("momentum"), make("momentum")
        assert a.params_hash == b.params_hash and len(a.params_hash) == 64
        assert make("momentum", lookback=100).params_hash != a.params_hash
        assert make("breakout").params_hash != a.params_hash

    def test_invalid_params_rejected(self):
        with pytest.raises(ValidationError):
            make("momentum", lookbak=100)  # typo
        with pytest.raises(ValidationError, match="fast must be shorter"):
            make("ma_crossover", fast=50, slow=20)
        with pytest.raises(ValidationError):
            make("breakout", stop_atr=0.1)
        params = make("momentum").params
        assert isinstance(params, StrategyParams)
        with pytest.raises(ValidationError):
            params.lookback = 5  # type: ignore[misc]  # frozen

    def test_build_strategies(self):
        entries = {
            "momentum": StrategyEntry(params={"lookback": 100}),
            "breakout": StrategyEntry(enabled=False),
        }
        assert [s.name for s in build_strategies(entries)] == ["momentum"]
        assert len(build_strategies(entries, include_disabled=True)) == 2
        with pytest.raises(ConfigurationError, match="unknown strategies in config: nope"):
            build_strategies({"nope": StrategyEntry()})
        with pytest.raises(ConfigurationError, match="invalid parameters for strategy momentum"):
            build_strategies({"momentum": StrategyEntry(params={"lookback": "secret-ish"})})
        try:
            build_strategies({"momentum": StrategyEntry(params={"lookback": "secret-ish"})})
        except ConfigurationError as exc:
            assert "secret-ish" not in str(exc)  # input values are never echoed

    def test_describe(self):
        info = make("relative_strength").describe()
        assert info["name"] == "relative_strength" and info["required_bars"] == 64
        assert info["timeframes"] == ["1Day"]


def test_strategy_signals_on_shifted_history_keep_bar_alignment():
    """Signal bar timestamps are the decision-time bar, also when frames differ in length."""
    f = UP.iloc[:220]
    as_of = f["available_at"].iloc[-1]
    sig = one(make("momentum"), f, as_of=as_of)
    assert sig.bar_ts == f.index[-1].to_pydatetime()
    assert CAL.local_date(sig.bar_ts) == CAL.last_completed_session(as_of)


def test_signal_replace_keeps_validation():
    sig = one(make("momentum"), UP)
    with pytest.raises(ValueError):
        dataclasses.replace(sig, stop=sig.entry + 1)
    assert date.fromisoformat(sig.to_dict()["as_of"][:10]) == sig.as_of.date()


class TestPullback:
    """Known-answer paths (SYNTHETIC): a steady uptrend, a shallow 4-session dip to
    the 20-session EMA, then a close above the previous high."""

    @staticmethod
    def path(dip: float, resume: float) -> pd.DataFrame:
        closes = [100.0 * 1.004**i for i in range(250)]
        for _ in range(4):
            closes.append(closes[-1] * (1 - dip))
        closes.append(closes[-1] * (1 + resume))
        return frame_from_closes(closes, CAL)

    def test_buys_the_resumption_after_a_shallow_pullback(self):
        sig = one(make("pullback"), self.path(0.012, 0.02))
        assert sig.action is SignalAction.BUY, sig.reason
        assert "pullback" in sig.reason and "above the previous high" in sig.reason
        assert 1.0 <= sig.indicators["pullback_atr"] <= 4.0
        assert sig.stop == pytest.approx(sig.entry - 2.0 * sig.indicators["atr"])
        assert sig.risk_reward == pytest.approx(2.0)

    def test_no_resumption_no_entry(self):
        # The last bar keeps falling: still a pullback, not yet a resumption.
        sig = one(make("pullback"), self.path(0.012, -0.005))
        assert sig.action is SignalAction.HOLD and "previous high" in sig.reason

    def test_deep_drop_is_not_a_pullback(self):
        sig = one(make("pullback"), self.path(0.05, 0.02))
        assert sig.action is not SignalAction.BUY

    def test_parameters_are_checked(self):
        with pytest.raises(ValueError):
            make("pullback", min_pullback_atr=3, max_pullback_atr=2)
        with pytest.raises(ValueError):
            make("pullback", rsi_min=60, rsi_max=50)
