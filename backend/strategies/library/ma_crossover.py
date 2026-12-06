from __future__ import annotations

from typing import Literal

import pandas as pd
from pydantic import Field, model_validator

from backend.strategies import indicators as ind
from backend.strategies.base import (
    Check,
    FixedTargetParams,
    Signal,
    Strategy,
    check_fast_slow,
    fmt,
    last,
)
from backend.strategies.context import MarketContext


class CrossoverParams(FixedTargetParams):
    fast: int = Field(default=20, ge=2, le=200)
    slow: int = Field(default=50, ge=5, le=400)
    average: Literal["sma", "ema"] = "sma"
    min_relative_volume: float = Field(default=0.0, ge=0.0, le=10.0)
    volume_period: int = Field(default=20, ge=2, le=100)

    _fast_slow = model_validator(mode="after")(check_fast_slow)


class MovingAverageCrossoverStrategy(Strategy):
    """Moving-average crossover.

    BUY on the bar where the fast average crosses above the slow one, SELL on
    the bar where it crosses below; optionally only on above-average volume
    (``min_relative_volume`` > 0). Signals fire only on the crossing bar, so
    they are events, not states. Confidence is the distance of the close from
    the slow average in units of 2 ATR (capped at 1): a heuristic.
    """

    name = "ma_crossover"
    version = "1"
    description = "Fast moving average crossing the slow one, optionally volume-confirmed."
    Params = CrossoverParams
    params: CrossoverParams

    @property
    def required_bars(self) -> int:
        p = self.params
        needed = [p.slow + 1, p.atr_period + 1]
        if p.min_relative_volume > 0:
            needed.append(p.volume_period + 1)
        return max(needed)

    def _ma(self, c: pd.Series, n: int) -> pd.Series:
        return ind.ema(c, n) if self.params.average == "ema" else ind.sma(c, n)

    def evaluate(self, symbol: str, bars: pd.DataFrame, context: MarketContext) -> Signal:
        p = self.params
        c = bars["close"].astype(float)
        fast, slow = self._ma(c, p.fast), self._ma(c, p.slow)
        up = bool(ind.crossover(fast, slow).iloc[-1])
        down = bool(ind.crossunder(fast, slow).iloc[-1])
        rv = last(ind.relative_volume(bars["volume"], p.volume_period))
        atr = self.atr(bars)
        close, slow_now = float(c.iloc[-1]), last(slow)
        avg = p.average.upper()
        snap = {
            "close": close,
            f"{p.average}_{p.fast}": last(fast),
            f"{p.average}_{p.slow}": slow_now,
            "relative_volume": rv,
        }
        if slow_now is None:
            return self.hold(symbol, context, bars, "indicators still in warm-up", snap)
        long = [Check(f"{avg}{p.fast} crossed above {avg}{p.slow} on the latest bar", up)]
        short = [Check(f"{avg}{p.fast} crossed below {avg}{p.slow} on the latest bar", down)]
        if p.min_relative_volume > 0:
            vol_ok = rv is not None and rv >= p.min_relative_volume
            vol_check = Check(
                f"relative volume {fmt(rv)} (needs >= {p.min_relative_volume:g})", vol_ok
            )
            long.append(vol_check)
            short.append(vol_check)
        confidence = abs(close - slow_now) / (2 * atr) if atr > 0 else 0.0
        return self.signal_from(
            symbol,
            context,
            bars,
            long,
            short,
            atr=atr,
            confidence=min(1.0, confidence),
            indicators=snap,
        )
