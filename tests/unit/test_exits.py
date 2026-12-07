"""Exit policy (trailing, time, trend invalidation, regime, earnings) and its use in
the backtester. Made-up SYNTHETIC prices."""

from __future__ import annotations

import pytest

from backend.backtesting.costs import CostModel
from backend.backtesting.engine import Backtester
from backend.core.config import ExitPolicyConfig, RiskConfig
from backend.risk.engine import RiskEngine
from backend.strategies.exits import OpenPosition, evaluate_exit
from tests.fixtures import frame_from_closes
from tests.unit.test_backtesting import CAL, SIMPLE_COSTS, START, Scripted, days, history

POLICY = ExitPolicyConfig()  # defaults: trail 3 ATR after 1R, hold 2-10 (cap 20), SMA20


def bars(closes):
    return frame_from_closes(closes, CAL, start=START)


def pos(entry=100.0, stop=95.0, held=3, highest=None, initial=None):
    return OpenPosition("X", entry, initial or stop, stop, held, highest or entry)


def test_no_exit_in_a_quiet_uptrend():
    d = evaluate_exit(pos(), bars([100 + 0.1 * i for i in range(40)]), POLICY)
    assert not d.exit and d.reason is None


def test_trailing_stop_starts_after_one_r_and_never_lowers():
    closes = [100.0] * 30 + [101, 103, 106, 108]  # +8 on 5 of risk: past 1R
    b = bars(closes)
    d = evaluate_exit(pos(stop=95.0, highest=108), b, POLICY)
    assert d.new_stop is not None and 95 < d.new_stop < 108
    # Below 1R: no trailing.
    assert evaluate_exit(pos(stop=95.0), bars([100.0] * 30 + [102, 104]), POLICY).new_stop is None
    # A stop already above the trail is never lowered.
    assert evaluate_exit(pos(stop=107.5, initial=95.0, highest=108), b, POLICY).new_stop is None


def test_trend_invalidation_waits_for_minimum_holding():
    closes = [100.0 + 0.5 * i for i in range(30)] + [100.0]  # final close below SMA20
    b = bars(closes)
    assert evaluate_exit(pos(held=1), b, POLICY).exit is False
    d = evaluate_exit(pos(held=2), b, POLICY)
    assert d.exit and d.reason == "trend_invalidation"


@pytest.mark.parametrize(("held", "exits"), [(9, False), (10, False), (19, False), (20, True)])
def test_time_exit_extends_while_trend_is_intact_up_to_the_hard_cap(held, exits):
    up = bars([100.0 + 0.5 * i for i in range(40)])  # intact trend, above entry
    d = evaluate_exit(pos(entry=100.0, held=held), up, POLICY)
    assert d.exit is exits and (d.reason == "time_exit" if exits else True)


def test_time_exit_when_trend_not_intact_or_extension_disabled():
    flat = bars([100.0] * 40)  # close equals SMA: not intact
    d = evaluate_exit(pos(entry=100.0, held=10), flat, POLICY)
    assert d.exit and d.reason == "time_exit"
    up = bars([100.0 + 0.5 * i for i in range(40)])
    strict = POLICY.model_copy(update={"extend_if_trend_intact": False})
    assert evaluate_exit(pos(held=10), up, strict).reason == "time_exit"


def test_regime_and_earnings_exits():
    up = bars([100.0 + 0.5 * i for i in range(40)])
    assert evaluate_exit(pos(), up, POLICY, regime_exit=True).reason == "regime_exit"
    assert evaluate_exit(pos(), up, POLICY, sessions_to_earnings=1).reason == "earnings_exit"
    assert evaluate_exit(pos(), up, POLICY, sessions_to_earnings=2).exit is False
    hold = POLICY.model_copy(update={"earnings_policy": "hold"})
    assert evaluate_exit(pos(), up, hold, sessions_to_earnings=0).exit is False


def test_policy_config_validation():
    with pytest.raises(ValueError):
        ExitPolicyConfig(min_holding_sessions=5, max_holding_sessions=3)
    with pytest.raises(ValueError):
        ExitPolicyConfig(max_holding_sessions=10, hard_max_holding_sessions=5)


# -- in the backtester ----------------------------------------------------------------------


def bt(frames, **kw):
    risk = RiskConfig(
        min_avg_dollar_volume=0, max_portfolio_risk_pct=0.10, max_sector_exposure_pct=1.0
    )
    return Backtester(
        history=history(frames),
        calendar=CAL,
        costs=CostModel(SIMPLE_COSTS),
        risk=RiskEngine(risk),
        initial_capital=100_000.0,
        **kw,
    )


def test_backtest_time_exit_and_trailing_stop():
    d = days(80)
    # Rises steadily (+1/session) then goes flat: trail raised, then time exit.
    closes = [100.0] * 30 + [100.0 + i for i in range(1, 16)] + [115.0] * 35
    frames = {"AAA": bars(closes)}
    strat = Scripted(buys=[d[30]], stop=0.97, target=2.0)
    res = bt(frames, exits=POLICY).run(strat, ["AAA"], d[25:])
    (trade,) = res.trades
    assert trade.exit_reason in ("time_exit", "trend_invalidation", "stop")
    assert res.order_stats["trailing_stop_raised"] >= 1
    # Without the policy the position is held until the backtest ends.
    (plain,) = bt(frames).run(strat, ["AAA"], d[25:]).trades
    assert plain.exit_reason == "end_of_backtest"


def test_backtest_regime_blocks_entries_and_forces_exit():
    d = days(60)
    frames = {"AAA": bars([100.0 + 0.2 * i for i in range(60)])}
    strat = Scripted(buys=[d[30]], stop=0.95, target=2.0)
    blocked = {
        x: {
            "regime": "strong_bearish",
            "allow_new_entries": False,
            "exposure_multiplier": 0.0,
            "exit_positions": True,
        }
        for x in d
    }
    res = bt(frames, regime=blocked).run(strat, ["AAA"], d[25:])
    assert res.trades == [] and res.order_stats["risk_rejected_market_regime"] == 1
    # Bullish until d[35], then an exit-positions regime: exit at the next open.
    mixed = {
        x: {
            "regime": "moderate_bullish",
            "allow_new_entries": True,
            "exposure_multiplier": 1.0,
            "exit_positions": False,
        }
        for x in d
    }
    for x in d[35:]:
        mixed[x] = blocked[x]
    (trade,) = bt(frames, regime=mixed, exits=POLICY).run(strat, ["AAA"], d[25:]).trades
    assert trade.exit_reason == "regime_exit" and trade.exit_session == d[36]


def test_missing_regime_session_means_no_entries():
    d = days(60)
    frames = {"AAA": bars([100.0 + 0.2 * i for i in range(60)])}
    res = bt(frames, regime={}).run(Scripted(buys=[d[30]], target=2.0), ["AAA"], d[25:])
    assert res.trades == []


def test_backtest_exits_before_earnings():
    d = days(60)
    frames = {"AAA": bars([100.0 + 0.2 * i for i in range(60)])}
    strat = Scripted(buys=[d[30]], stop=0.95, target=2.0)
    res = bt(frames, exits=POLICY, earnings={"AAA": [d[40]]}).run(strat, ["AAA"], d[25:])
    (trade,) = res.trades
    # Decision at d[38]'s close: earnings 1 session after the next one -> exit at d[39] open.
    assert trade.exit_reason == "earnings_exit" and trade.exit_session == d[39]
