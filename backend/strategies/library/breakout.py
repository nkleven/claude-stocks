from __future__ import annotations

import pandas as pd
from pydantic import Field

from backend.strategies import indicators as ind
from backend.strategies.base import Check, FixedTargetParams, Signal, Strategy, fmt, last
from backend.strategies.context import MarketContext


class BreakoutParams(FixedTargetParams):
    channel: int = Field(default=20, ge=5, le=252)
    volume_period: int = Field(default=20, ge=2, le=100)
    min_relative_volume: float = Field(default=1.5, ge=0.0, le=10.0)
    max_extension_atr: float = Field(default=1.5, gt=0.0, le=10.0)


class BreakoutStrategy(Strategy):
    """Donchian channel breakout on volume.

    BUY when the close exceeds the highest high of the previous ``channel`` bars
    on at least ``min_relative_volume`` x average volume, unless the close is
    already more than ``max_extension_atr`` ATR beyond the breakout level (no
    chasing). SELL is the mirror image (breakdown below the channel low).
    Confidence grows with relative volume, 1 at 3x: a heuristic.
    """

    name = "breakout"
    version = "1"
    description = "Close beyond the prior 20-bar range on above-average volume."
    Params = BreakoutParams
    params: BreakoutParams

    @property
    def required_bars(self) -> int:
        p = self.params
        return max(p.channel + 1, p.volume_period + 1, p.atr_period + 1)

    def evaluate(self, symbol: str, bars: pd.DataFrame, context: MarketContext) -> Signal:
        p = self.params
        h, low, c = (bars[k].astype(float) for k in ("high", "low", "close"))
        channel = ind.donchian(h, low, p.channel)
        upper, lower = last(channel["upper"]), last(channel["lower"])
        rv = last(ind.relative_volume(bars["volume"], p.volume_period))
        atr = self.atr(bars)
        close = float(c.iloc[-1])
        snap = {
            "close": close,
            f"channel_high_{p.channel}": upper,
            f"channel_low_{p.channel}": lower,
            "relative_volume": rv,
        }
        if upper is None or lower is None or rv is None or not atr > 0:
            return self.hold(symbol, context, bars, "indicators still in warm-up", snap)
        ext_up, ext_down = (close - upper) / atr, (lower - close) / atr
        volume = Check(
            f"relative volume {fmt(rv)} (needs >= {p.min_relative_volume:g})",
            rv >= p.min_relative_volume,
        )
        long = [
            Check(
                f"close {fmt(close)} above prior {p.channel}-bar high {fmt(upper)}", close > upper
            ),
            volume,
            Check(
                f"{ext_up:.2f} ATR beyond the breakout level (max {p.max_extension_atr:g})",
                ext_up <= p.max_extension_atr,
            ),
        ]
        short = [
            Check(
                f"close {fmt(close)} below prior {p.channel}-bar low {fmt(lower)}", close < lower
            ),
            volume,
            Check(
                f"{ext_down:.2f} ATR beyond the breakdown level (max {p.max_extension_atr:g})",
                ext_down <= p.max_extension_atr,
            ),
        ]
        return self.signal_from(
            symbol,
            context,
            bars,
            long,
            short,
            atr=atr,
            confidence=min(1.0, max(0.0, (rv - 1.0) / 2.0)),
            indicators=snap,
        )
