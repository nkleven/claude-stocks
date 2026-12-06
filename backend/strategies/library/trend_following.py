from __future__ import annotations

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


class TrendFollowingParams(FixedTargetParams):
    fast: int = Field(default=50, ge=5, le=200)
    slow: int = Field(default=200, ge=20, le=400)
    slope_window: int = Field(default=20, ge=1, le=100)
    adx_period: int = Field(default=14, ge=2, le=50)
    adx_threshold: float = Field(default=25.0, ge=10, le=60)
    stop_atr: float = Field(default=3.0, ge=0.5, le=10.0)

    _fast_slow = model_validator(mode="after")(check_fast_slow)


class TrendFollowingStrategy(Strategy):
    """Join established trends.

    BUY when the trend filter is up (close above the slow SMA, fast SMA above
    slow SMA and rising), ADX shows a strong trend, and +DI leads -DI. SELL is
    the mirror image. A wide 3-ATR stop gives trends room. Confidence is
    ADX / 50 (capped at 1): a heuristic, not a probability.
    """

    name = "trend_following"
    version = "1"
    description = "Established up/down trends confirmed by ADX and directional movement."
    Params = TrendFollowingParams
    params: TrendFollowingParams

    @property
    def required_bars(self) -> int:
        p = self.params
        return max(p.slow, p.fast + p.slope_window, 2 * p.adx_period, p.atr_period + 1)

    def evaluate(self, symbol: str, bars: pd.DataFrame, context: MarketContext) -> Signal:
        p = self.params
        h, low, c = (bars[k].astype(float) for k in ("high", "low", "close"))
        trend = last(ind.trend_direction(c, p.fast, p.slow, p.slope_window))
        dmi = ind.adx(h, low, c, p.adx_period)
        adx, pdi, mdi = last(dmi["adx"]), last(dmi["plus_di"]), last(dmi["minus_di"])
        atr = self.atr(bars)
        snap = {
            "close": float(c.iloc[-1]),
            "trend": trend,
            f"sma_{p.fast}": last(ind.sma(c, p.fast)),
            f"sma_{p.slow}": last(ind.sma(c, p.slow)),
            "adx": adx,
            "plus_di": pdi,
            "minus_di": mdi,
        }
        if trend is None or adx is None or pdi is None or mdi is None:
            return self.hold(symbol, context, bars, "indicators still in warm-up", snap)
        strong = Check(f"ADX {fmt(adx, 1)} (needs >= {p.adx_threshold:g})", adx >= p.adx_threshold)
        long = [
            Check(
                f"uptrend (SMA{p.fast} > SMA{p.slow}, rising, close above SMA{p.slow})",
                trend == 1.0,
            ),
            strong,
            Check(f"+DI {fmt(pdi, 1)} above -DI {fmt(mdi, 1)}", pdi > mdi),
        ]
        short = [
            Check(
                f"downtrend (SMA{p.fast} < SMA{p.slow}, falling, close below SMA{p.slow})",
                trend == -1.0,
            ),
            strong,
            Check(f"-DI {fmt(mdi, 1)} above +DI {fmt(pdi, 1)}", mdi > pdi),
        ]
        return self.signal_from(
            symbol,
            context,
            bars,
            long,
            short,
            atr=atr,
            confidence=min(1.0, adx / 50.0),
            indicators=snap,
        )
