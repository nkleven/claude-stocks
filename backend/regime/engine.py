"""Market regime classification: a pure function of completed daily closes.

Inputs are daily close series that the caller has already cut at the decision
time (only bars available then). Five components, each scored in [-1, 1]:

* ``trend``      index ETFs (S&P 500, Nasdaq-100, Russell 2000 proxies) against
                 their 50- and 200-session averages and the 50-session slope;
* ``momentum``   63-session index returns (tanh of return / 10 %);
* ``breadth``    share of the stock universe above its 50- and 200-session
                 averages;
* ``volatility`` 20-session annualized realized volatility of the S&P 500 proxy
                 (and whether it is rising against its 60-session level);
* ``sectors``    share of sector ETFs with a positive 20-session return.

The composite is the weighted mean of the components that could be measured.
Regimes by composite: >= 0.5 strong bullish, >= 0.15 moderate bullish, > -0.15
neutral, > -0.5 moderate bearish, else strong bearish. Without the S&P 500
proxy, or with fewer than three measurable components, the regime is
``unknown`` and the conservative policy for ``unknown`` applies.

The classification is descriptive and lags turning points by construction. It
reduces exposure through human-configured policy only (``regime:`` in
config/trading.yaml); it can never raise a risk limit.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

import numpy as np
import pandas as pd

TRADING_DAYS = 252


class Regime(StrEnum):
    STRONG_BULLISH = "strong_bullish"
    MODERATE_BULLISH = "moderate_bullish"
    NEUTRAL = "neutral"
    MODERATE_BEARISH = "moderate_bearish"
    STRONG_BEARISH = "strong_bearish"
    UNKNOWN = "unknown"


REGIME_ORDER = (
    Regime.STRONG_BEARISH,
    Regime.MODERATE_BEARISH,
    Regime.NEUTRAL,
    Regime.MODERATE_BULLISH,
    Regime.STRONG_BULLISH,
)

DEFAULT_WEIGHTS: dict[str, float] = {
    "trend": 0.30,
    "momentum": 0.20,
    "breadth": 0.20,
    "volatility": 0.20,
    "sectors": 0.10,
}


def classify(score: float) -> Regime:
    if not math.isfinite(score):
        return Regime.UNKNOWN
    if score >= 0.5:
        return Regime.STRONG_BULLISH
    if score >= 0.15:
        return Regime.MODERATE_BULLISH
    if score > -0.15:
        return Regime.NEUTRAL
    if score > -0.5:
        return Regime.MODERATE_BEARISH
    return Regime.STRONG_BEARISH


@dataclass(frozen=True)
class RegimeInputs:
    indexes: Mapping[str, pd.Series]  # e.g. SPY, QQQ, IWM closes
    universe: Mapping[str, pd.Series] = field(default_factory=dict)
    sectors: Mapping[str, pd.Series] = field(default_factory=dict)
    primary: str = "SPY"


@dataclass(frozen=True)
class RegimeResult:
    regime: Regime
    score: float | None
    components: dict[str, float | None]
    details: dict[str, Any]
    reasons: tuple[str, ...]
    as_of_bar: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "regime": self.regime.value,
            "score": self.score,
            "components": dict(self.components),
            "details": self.details,
            "reasons": list(self.reasons),
            "as_of_bar": self.as_of_bar,
        }


def _clip(x: float) -> float:
    return float(max(-1.0, min(1.0, x)))


def _clean(series: pd.Series | None) -> pd.Series:
    if series is None:
        return pd.Series(dtype=float)
    s = pd.Series(series, dtype=float).dropna()
    return s[s > 0]


def _index_trend(close: pd.Series) -> float | None:
    if len(close) < 200:
        return None
    last = float(close.iloc[-1])
    sma50 = close.rolling(50).mean()
    sma200 = float(close.iloc[-200:].mean())
    s50, s50_prev = float(sma50.iloc[-1]), float(sma50.iloc[-21])
    parts = [
        1.0 if last > s50 else -1.0,
        1.0 if last > sma200 else -1.0,
        1.0 if s50 > sma200 else -1.0,
        _clip((s50 / s50_prev - 1) / 0.02),  # 50-session average slope over a month
    ]
    return float(np.mean(parts))


def _breadth(universe: Mapping[str, pd.Series]) -> tuple[float | None, dict[str, Any]]:
    above50 = above200 = n50 = n200 = 0
    for series in universe.values():
        c = _clean(series)
        if len(c) >= 50:
            n50 += 1
            above50 += int(c.iloc[-1] > c.iloc[-50:].mean())
        if len(c) >= 200:
            n200 += 1
            above200 += int(c.iloc[-1] > c.iloc[-200:].mean())
    detail = {
        "pct_above_50": above50 / n50 if n50 else None,
        "pct_above_200": above200 / n200 if n200 else None,
        "measured": n50,
    }
    if n50 < 5:
        return None, detail
    parts = [(above50 / n50 - 0.5) * 2]
    if n200 >= 5:
        parts.append((above200 / n200 - 0.5) * 2)
    return float(np.mean(parts)), detail


def _volatility(close: pd.Series) -> tuple[float | None, dict[str, Any]]:
    if len(close) < 61:
        return None, {}
    r = np.log(close).diff().dropna()
    vol20 = float(r.iloc[-20:].std(ddof=1) * math.sqrt(TRADING_DAYS))
    vol60 = float(r.iloc[-60:].std(ddof=1) * math.sqrt(TRADING_DAYS))
    # 12 % annualized or lower scores +1, 35 % or higher scores -1, linear between.
    level = _clip(1 - 2 * (vol20 - 0.12) / (0.35 - 0.12))
    rising = vol60 > 0 and vol20 > 1.25 * vol60
    score = _clip(level - (0.5 if rising else 0.0))
    return score, {"realized_vol_20": vol20, "realized_vol_60": vol60, "vol_rising": rising}


def evaluate(inputs: RegimeInputs, weights: Mapping[str, float] | None = None) -> RegimeResult:
    weights = dict(weights or DEFAULT_WEIGHTS)
    reasons: list[str] = []
    details: dict[str, Any] = {}
    indexes = {k: _clean(v) for k, v in inputs.indexes.items()}
    primary = indexes.get(inputs.primary)
    components: dict[str, float | None] = dict.fromkeys(DEFAULT_WEIGHTS)

    if primary is None or len(primary) < 200:
        n = 0 if primary is None else len(primary)
        return RegimeResult(
            Regime.UNKNOWN,
            None,
            components,
            {"primary_bars": n},
            (f"{inputs.primary} history too short ({n} bars, need 200): regime unknown",),
            None if primary is None or not len(primary) else str(primary.index[-1]),
        )

    trends = {k: _index_trend(v) for k, v in indexes.items()}
    measured = [v for v in trends.values() if v is not None]
    components["trend"] = float(np.mean(measured)) if measured else None
    details["index_trend"] = trends

    moms = {}
    for k, v in indexes.items():
        if len(v) > 63:
            moms[k] = float(v.iloc[-1] / v.iloc[-64] - 1)
    details["index_return_63"] = moms
    if moms:
        components["momentum"] = float(np.mean([math.tanh(m / 0.10) for m in moms.values()]))

    components["breadth"], details["breadth"] = _breadth(inputs.universe)
    components["volatility"], details["volatility"] = _volatility(primary)

    sector_returns = {}
    for k, v in inputs.sectors.items():
        c = _clean(v)
        if len(c) > 20:
            sector_returns[k] = float(c.iloc[-1] / c.iloc[-21] - 1)
    details["sector_return_20"] = sector_returns
    if len(sector_returns) >= 3:
        pos = sum(1 for r in sector_returns.values() if r > 0) / len(sector_returns)
        components["sectors"] = (pos - 0.5) * 2

    usable = {k: v for k, v in components.items() if v is not None}
    for k, v in components.items():
        if v is None:
            reasons.append(f"{k}: not measurable from the available data")
    if len(usable) < 3:
        reasons.append(f"only {len(usable)} components measurable (need 3): regime unknown")
        return RegimeResult(
            Regime.UNKNOWN, None, components, details, tuple(reasons), str(primary.index[-1])
        )
    total_w = sum(weights[k] for k in usable)
    score = sum(weights[k] * v for k, v in usable.items()) / total_w
    regime = classify(score)
    for k, v in usable.items():
        reasons.append(f"{k} {v:+.2f}")
    reasons.insert(0, f"composite {score:+.2f} -> {regime.value}")
    return RegimeResult(
        regime, float(score), components, details, tuple(reasons), str(primary.index[-1])
    )


@dataclass(frozen=True)
class RegimeAction:
    """What the configured policy allows under a regime. Only ever tightens."""

    regime: Regime
    allow_new_entries: bool
    exposure_multiplier: float  # applied to the gross-exposure limit, in [0, 1]
    exit_positions: bool  # strategies' regime-exit rule fires


def policy_for(regime: Regime, policy: Any) -> RegimeAction:
    """``policy`` is a ``RegimePolicyConfig`` (duck-typed to keep this module pure)."""
    rule = policy.rules[regime.value]
    return RegimeAction(
        regime=regime,
        allow_new_entries=bool(rule.allow_new_entries),
        exposure_multiplier=float(min(1.0, max(0.0, rule.exposure_multiplier))),
        exit_positions=bool(rule.exit_positions),
    )


def regime_series(
    inputs: RegimeInputs, dates: Sequence[pd.Timestamp], weights: Mapping[str, float] | None = None
) -> dict[pd.Timestamp, RegimeResult]:
    """Regime at each date using only closes up to that date (for backtests)."""
    out = {}
    for d in dates:
        cut = RegimeInputs(
            indexes={k: v.loc[:d] for k, v in inputs.indexes.items()},
            universe={k: v.loc[:d] for k, v in inputs.universe.items()},
            sectors={k: v.loc[:d] for k, v in inputs.sectors.items()},
            primary=inputs.primary,
        )
        out[d] = evaluate(cut, weights)
    return out
