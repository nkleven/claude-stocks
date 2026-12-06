from __future__ import annotations

import pandas as pd
from pydantic import Field

from backend.strategies import indicators as ind
from backend.strategies.base import Check, FixedTargetParams, Signal, Strategy, fmt, last
from backend.strategies.context import MarketContext


class VolumeParams(FixedTargetParams):
    volume_period: int = Field(default=20, ge=2, le=100)
    min_relative_volume: float = Field(default=2.0, ge=1.0, le=20.0)
    close_location: float = Field(default=0.75, ge=0.5, le=1.0)
    obv_sma: int = Field(default=20, ge=2, le=100)
    trend_sma: int = Field(default=50, ge=5, le=400)


class VolumeStrategy(Strategy):
    """Accumulation / distribution on heavy volume.

    BUY on an up bar with at least ``min_relative_volume`` x average volume that
    closes in the top part of its range (``close_location``), with on-balance
    volume above its average (buying pressure building) and the close above
    its moving average. SELL is the mirror image (distribution). Confidence
    grows with relative volume, 1 at 5x: a heuristic.
    """

    name = "volume"
    version = "1"
    description = "Heavy-volume up bars closing strong, with OBV confirming accumulation."
    Params = VolumeParams
    params: VolumeParams

    @property
    def required_bars(self) -> int:
        p = self.params
        return max(p.volume_period + 1, p.obv_sma, p.trend_sma, p.atr_period + 1, 2)

    def evaluate(self, symbol: str, bars: pd.DataFrame, context: MarketContext) -> Signal:
        p = self.params
        h, low, c = (bars[k].astype(float) for k in ("high", "low", "close"))
        v = bars["volume"].astype(float)
        close, prev = float(c.iloc[-1]), float(c.iloc[-2])
        rng = float(h.iloc[-1] - low.iloc[-1])
        clv = (close - float(low.iloc[-1])) / rng if rng > 0 else 0.5
        rv = last(ind.relative_volume(v, p.volume_period))
        obv = ind.obv(c, v)
        obv_now, obv_avg = last(obv), last(ind.sma(obv, p.obv_sma))
        trend = last(ind.sma(c, p.trend_sma))
        atr = self.atr(bars)
        snap = {
            "close": close,
            "previous_close": prev,
            "close_location": clv,
            "relative_volume": rv,
            "obv": obv_now,
            f"obv_sma_{p.obv_sma}": obv_avg,
            f"sma_{p.trend_sma}": trend,
        }
        if rv is None or obv_now is None or obv_avg is None or trend is None:
            return self.hold(symbol, context, bars, "indicators still in warm-up", snap)
        heavy = Check(
            f"relative volume {fmt(rv)} (needs >= {p.min_relative_volume:g})",
            rv >= p.min_relative_volume,
        )
        long = [
            heavy,
            Check(f"up bar ({fmt(prev)} -> {fmt(close)})", close > prev),
            Check(
                f"close in the top {1 - p.close_location:.0%} of the bar's range "
                f"(location {clv:.2f})",
                clv >= p.close_location,
            ),
            Check(f"OBV above its {p.obv_sma}-bar average", obv_now > obv_avg),
            Check(f"close above SMA{p.trend_sma} {fmt(trend)}", close > trend),
        ]
        short = [
            heavy,
            Check(f"down bar ({fmt(prev)} -> {fmt(close)})", close < prev),
            Check(
                f"close in the bottom {1 - p.close_location:.0%} of the bar's range "
                f"(location {clv:.2f})",
                clv <= 1 - p.close_location,
            ),
            Check(f"OBV below its {p.obv_sma}-bar average", obv_now < obv_avg),
            Check(f"close below SMA{p.trend_sma} {fmt(trend)}", close < trend),
        ]
        return self.signal_from(
            symbol,
            context,
            bars,
            long,
            short,
            atr=atr,
            confidence=min(1.0, max(0.0, (rv - 1.0) / 4.0)),
            indicators=snap,
        )
