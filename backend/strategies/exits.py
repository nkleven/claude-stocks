"""Position exit policy shared by backtests and the trading loop.

A pure function of one open long position, its completed daily bars up to the
decision time and a few facts (regime rule, sessions until earnings). It is
evaluated after a session's close, on the *completed* daily candle only, and
its decisions execute at the next session's open. Stops and targets themselves
are protective orders at the broker (or simulated as such in backtests); this
policy only decides additional exits and when to raise the stop.

Order of evaluation (the first exit that applies wins):

1. ``regime_exit``        the regime rule says exit positions;
2. ``earnings_exit``      a scheduled earnings release is within the buffer and
                          the policy is ``exit_before``;
3. ``trend_invalidation`` close below SMA(n), once the minimum holding period
                          has passed;
4. ``time_exit``          the maximum holding period is reached, unless the trend
                          is intact (close above SMA(n) and above the entry) and
                          ``extend_if_trend_intact`` is set, in which case the
                          position is kept up to ``hard_max_holding_sessions``.

Independently, the trailing stop is raised (never lowered) to the highest close
since entry minus ``trailing_stop_atr`` ATRs once the position has gained
``trailing_activation_r`` times its initial risk.

Nothing forces a position closed merely because a calendar date was reached
while the strategy and risk policy allow holding it, except the hard cap.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

import pandas as pd

from backend.core.config import ExitPolicyConfig
from backend.strategies import indicators as ind


@dataclass(frozen=True)
class OpenPosition:
    symbol: str
    entry_price: float
    initial_stop: float
    stop: float
    sessions_held: int  # completed sessions since entry, the entry session included
    highest_close: float


@dataclass(frozen=True)
class ExitDecision:
    exit: bool
    reason: str | None  # regime_exit | earnings_exit | trend_invalidation | time_exit
    new_stop: float | None  # a higher stop to place, or None
    notes: tuple[str, ...] = ()


def evaluate_exit(
    position: OpenPosition,
    bars: pd.DataFrame,
    policy: ExitPolicyConfig,
    *,
    regime_exit: bool = False,
    sessions_to_earnings: int | None = None,
    atr_period: int = 14,
) -> ExitDecision:
    notes: list[str] = []
    if len(bars) == 0:
        return ExitDecision(False, None, None, ("no completed bars",))
    close = bars["close"].astype(float)
    last = float(close.iloc[-1])
    atr_series = ind.atr(bars["high"].astype(float), bars["low"].astype(float), close, atr_period)
    atr = float(atr_series.iloc[-1]) if len(atr_series) else math.nan

    # -- trailing stop -----------------------------------------------------------------
    new_stop = None
    risk = position.entry_price - position.initial_stop
    highest = max(position.highest_close, last)
    if policy.trailing_stop_atr > 0 and risk > 0 and math.isfinite(atr) and atr > 0:
        if highest - position.entry_price >= policy.trailing_activation_r * risk:
            trail = highest - policy.trailing_stop_atr * atr
            if trail > position.stop and trail < last:
                new_stop = trail
                notes.append(f"trailing stop raised to {trail:.2f}")

    # -- exits -------------------------------------------------------------------------
    if policy.regime_exit and regime_exit:
        return ExitDecision(True, "regime_exit", new_stop, (*notes, "regime rule: exit"))
    if (
        policy.earnings_policy == "exit_before"
        and sessions_to_earnings is not None
        and 0 <= sessions_to_earnings <= policy.earnings_buffer_sessions
    ):
        return ExitDecision(
            True,
            "earnings_exit",
            new_stop,
            (*notes, f"earnings in {sessions_to_earnings} session(s)"),
        )
    n = policy.trend_invalidation_sma
    sma = None
    if n > 0 and len(close) >= n:
        sma = float(close.iloc[-n:].mean())
    if sma is not None and position.sessions_held >= policy.min_holding_sessions and last < sma:
        return ExitDecision(
            True,
            "trend_invalidation",
            new_stop,
            (*notes, f"close {last:.2f} below SMA{n} {sma:.2f}"),
        )
    if position.sessions_held >= policy.max_holding_sessions:
        intact = sma is not None and last > sma and last > position.entry_price
        if (
            policy.extend_if_trend_intact
            and intact
            and position.sessions_held < policy.hard_max_holding_sessions
        ):
            notes.append(
                f"holding period {position.sessions_held} reached; trend intact, holding "
                f"(hard cap {policy.hard_max_holding_sessions})"
            )
        else:
            return ExitDecision(
                True,
                "time_exit",
                new_stop,
                (*notes, f"held {position.sessions_held} sessions"),
            )
    return ExitDecision(False, None, new_stop, tuple(notes))
