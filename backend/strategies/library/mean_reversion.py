from __future__ import annotations

import pandas as pd
from pydantic import Field

from backend.strategies import indicators as ind
from backend.strategies.base import Check, Signal, Strategy, StrategyParams, fmt, last
from backend.strategies.context import MarketContext


class MeanReversionParams(StrategyParams):
    bb_period: int = Field(default=20, ge=5, le=100)
    bb_k: float = Field(default=2.0, ge=1.0, le=4.0)
    rsi_period: int = Field(default=14, ge=2, le=50)
    rsi_oversold: float = Field(default=30.0, gt=0, lt=50)
    rsi_overbought: float = Field(default=70.0, gt=50, lt=100)
    trend_sma: int = Field(default=200, ge=20, le=400)
    min_reward_risk: float = Field(default=1.0, ge=0.5, le=10.0)


class MeanReversionStrategy(Strategy):
    """Buy oversold pullbacks inside a long-term uptrend.

    BUY when the close is below the lower Bollinger band, RSI is oversold, and
    the close is still above the long moving average (so it is a pullback, not a
    collapse). The target is the middle band; the signal is dropped when that
    target offers less than ``min_reward_risk`` against the ATR stop. SELL is
    the mirror image. Confidence is the distance outside the band in band
    widths (capped at 1): a heuristic.
    """

    name = "mean_reversion"
    version = "1"
    description = "Oversold pullbacks below the lower Bollinger band in an uptrend."
    Params = MeanReversionParams
    params: MeanReversionParams

    @property
    def required_bars(self) -> int:
        p = self.params
        return max(p.bb_period, p.rsi_period + 1, p.trend_sma, p.atr_period + 1)

    def evaluate(self, symbol: str, bars: pd.DataFrame, context: MarketContext) -> Signal:
        p = self.params
        c = bars["close"].astype(float)
        bb = ind.bollinger(c, p.bb_period, p.bb_k)
        mid, upper, lower = last(bb["middle"]), last(bb["upper"]), last(bb["lower"])
        pct_b = last(bb["percent_b"])
        rsi = last(ind.rsi(c, p.rsi_period))
        trend = last(ind.sma(c, p.trend_sma))
        atr = self.atr(bars)
        close = float(c.iloc[-1])
        snap = {
            "close": close,
            "bollinger_middle": mid,
            "bollinger_upper": upper,
            "bollinger_lower": lower,
            "percent_b": pct_b,
            "rsi": rsi,
            f"sma_{p.trend_sma}": trend,
        }
        if None in (mid, upper, lower, pct_b, rsi, trend):
            return self.hold(symbol, context, bars, "indicators still in warm-up", snap)
        assert mid is not None and upper is not None and lower is not None
        assert pct_b is not None and rsi is not None and trend is not None
        long = [
            Check(f"close {fmt(close)} below lower band {fmt(lower)}", close < lower),
            Check(f"RSI {fmt(rsi, 1)} (needs < {p.rsi_oversold:g})", rsi < p.rsi_oversold),
            Check(f"close above SMA{p.trend_sma} {fmt(trend)} (long-term uptrend)", close > trend),
        ]
        short = [
            Check(f"close {fmt(close)} above upper band {fmt(upper)}", close > upper),
            Check(f"RSI {fmt(rsi, 1)} (needs > {p.rsi_overbought:g})", rsi > p.rsi_overbought),
            Check(
                f"close below SMA{p.trend_sma} {fmt(trend)} (long-term downtrend)", close < trend
            ),
        ]
        return self.signal_from(
            symbol,
            context,
            bars,
            long,
            short,
            atr=atr,
            confidence=min(1.0, abs(pct_b - 0.5)),
            indicators=snap,
            target=mid,
            min_reward_risk=p.min_reward_risk,
        )
