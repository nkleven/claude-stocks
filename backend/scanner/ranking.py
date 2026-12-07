"""Ranking eligible symbols that have at least one long setup.

Score (0-100) = weighted sum of components, each in [0, 1]:

* ``setup`` (0.35): the best BUY signal among the priority strategies:
  0.6 x its heuristic confidence + 0.4 x min(reward/risk, 3) / 3;
* ``ai`` (0.25): only with a calibrated forecast: 0.5 x clip((p_up - 0.5) / 0.15)
  + 0.5 x clip(risk-adjusted return / 0.5); without one the component is 0 and
  its weight is *not* redistributed, so symbols without a validated model are
  not ranked as if they had one;
* ``relative_strength`` (0.25): percentile of the 63-session return against the
  benchmark among eligible symbols;
* ``volume`` (0.15): clip((20-session relative volume - 0.8) / 1.2).

Ties break on symbol. The score orders candidates; it is not a probability.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

WEIGHTS = {"setup": 0.35, "ai": 0.25, "relative_strength": 0.25, "volume": 0.15}

# Typical holding period per strategy when no forecast horizon is available.
STRATEGY_HOLDING = {"momentum": 10, "breakout": 5, "trend_following": 10, "pullback": 5}
PRIORITY_STRATEGIES = ("momentum", "breakout", "trend_following", "pullback")


def _clip(x: float) -> float:
    return max(0.0, min(1.0, x))


@dataclass
class Candidate:
    symbol: str
    strategy: str
    confidence: float
    reward_risk: float
    entry: float
    stop: float
    target: float
    reason: str
    relative_strength: float | None = None  # 63-session excess return
    volume_ratio: float | None = None
    forecast: Mapping[str, Any] | None = None  # AIService.forecast output
    components: dict[str, float] = field(default_factory=dict)
    score: float = 0.0
    horizon: int | None = None
    expected_return: float | None = None
    probability_up: float | None = None
    holding_sessions: int = 5
    all_setups: list[str] = field(default_factory=list)


def _best_forecast(forecast: Mapping[str, Any] | None) -> Mapping[str, Any] | None:
    if not forecast or forecast.get("best_horizon") is None:
        return None
    for h in forecast.get("horizons", []):
        if h.get("horizon") == forecast["best_horizon"]:
            return h
    return None


def score(candidates: list[Candidate]) -> list[Candidate]:
    """Fill components and scores; return candidates sorted best first."""
    rs_values = sorted(c.relative_strength for c in candidates if c.relative_strength is not None)

    def percentile(x: float | None) -> float:
        if x is None or not rs_values:
            return 0.0
        below = sum(1 for v in rs_values if v <= x)
        return below / len(rs_values)

    for c in candidates:
        setup = 0.6 * _clip(c.confidence) + 0.4 * min(c.reward_risk, 3.0) / 3.0
        best = _best_forecast(c.forecast)
        ai = 0.0
        c.horizon = STRATEGY_HOLDING.get(c.strategy, 5)
        c.holding_sessions = c.horizon
        if best is not None and best.get("probability_up") is not None:
            p = float(best["probability_up"])
            rar = best.get("risk_adjusted_return")
            ai = 0.5 * _clip((p - 0.5) / 0.15) + 0.5 * (_clip(rar / 0.5) if rar else 0.0)
            c.horizon = int(best["horizon"])
            c.holding_sessions = c.horizon
            c.probability_up = p
            c.expected_return = best.get("expected_return")
        vol = _clip(((c.volume_ratio or 0.0) - 0.8) / 1.2)
        c.components = {
            "setup": setup,
            "ai": ai,
            "relative_strength": percentile(c.relative_strength),
            "volume": vol,
        }
        c.score = 100.0 * sum(WEIGHTS[k] * v for k, v in c.components.items())
    return sorted(candidates, key=lambda c: (-c.score, c.symbol))
