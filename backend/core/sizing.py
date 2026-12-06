"""Risk-based position sizing arithmetic.

Pure functions shared by strategies (indicative sizes on signals) and the risk
engine (final sizes). The risk engine applies further limits on top.
"""

from __future__ import annotations

import math


def _check(entry: float, stop: float, risk_per_trade_pct: float, max_position_pct: float) -> float:
    if not (math.isfinite(entry) and math.isfinite(stop)) or entry <= 0 or stop <= 0:
        raise ValueError("entry and stop must be positive finite prices")
    risk_per_share = abs(entry - stop)
    if risk_per_share <= 0:
        raise ValueError("entry and stop must differ")
    if not 0 < risk_per_trade_pct <= 1 or not 0 < max_position_pct <= 1:
        raise ValueError("percentages must be in (0, 1]")
    return risk_per_share


def risk_based_position_pct(
    entry: float, stop: float, risk_per_trade_pct: float, max_position_pct: float
) -> float:
    """Position value as a fraction of equity such that hitting the stop loses
    ``risk_per_trade_pct`` of equity, capped at ``max_position_pct``.

    Equity-independent: value / equity = risk_pct * entry / |entry - stop|.
    """
    risk_per_share = _check(entry, stop, risk_per_trade_pct, max_position_pct)
    return min(risk_per_trade_pct * entry / risk_per_share, max_position_pct)


def risk_based_quantity(
    equity: float, entry: float, stop: float, risk_per_trade_pct: float, max_position_pct: float
) -> int:
    """Whole shares: floor(equity * risk_pct / |entry - stop|), capped by max position value."""
    risk_per_share = _check(entry, stop, risk_per_trade_pct, max_position_pct)
    if not math.isfinite(equity) or equity <= 0:
        return 0
    by_risk = equity * risk_per_trade_pct / risk_per_share
    by_value = equity * max_position_pct / entry
    return max(0, math.floor(min(by_risk, by_value)))
