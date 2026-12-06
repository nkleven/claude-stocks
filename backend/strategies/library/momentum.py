from __future__ import annotations

import math

import pandas as pd
from pydantic import Field

from backend.strategies import indicators as ind
from backend.strategies.base import Check, FixedTargetParams, Signal, Strategy, fmt, last, pct
from backend.strategies.context import MarketContext


class MomentumParams(FixedTargetParams):
    lookback: int = Field(default=126, ge=20, le=504)
    skip: int = Field(default=21, ge=0, le=63)
    min_return: float = Field(default=0.10, gt=0, le=2.0)
    trend_sma: int = Field(default=200, ge=20, le=400)
    rsi_period: int = Field(default=14, ge=2, le=50)
    rsi_overbought: float = Field(default=75.0, gt=50, lt=100)
    rsi_oversold: float = Field(default=25.0, gt=0, lt=50)
    stop_atr: float = Field(default=2.5, ge=0.5, le=10.0)


class MomentumStrategy(Strategy):
    """Time-series momentum.

    BUY when the return over ``lookback`` bars, measured up to ``skip`` bars ago
    (the most recent month is skipped because short-term returns tend to
    reverse), is at least ``min_return``, the close is above its long moving
    average, and RSI is not overbought. SELL is the mirror image. Confidence is
    the momentum divided by its expected noise (volatility x sqrt(time)), scaled
    to [0, 1] at 3 standard deviations: a heuristic, not a probability.
    """

    name = "momentum"
    version = "1"
    description = "Sustained gains over ~6 months (skipping the last month) in an uptrend."
    Params = MomentumParams
    params: MomentumParams

    @property
    def required_bars(self) -> int:
        p = self.params
        return max(p.lookback + p.skip + 1, p.trend_sma, p.rsi_period + 1, p.atr_period + 1)

    def evaluate(self, symbol: str, bars: pd.DataFrame, context: MarketContext) -> Signal:
        p = self.params
        c = bars["close"].astype(float)
        close = float(c.iloc[-1])
        mom = last(ind.rate_of_change(c, p.lookback).shift(p.skip))
        vol = last(ind.realized_volatility(c, p.lookback))
        trend = last(ind.sma(c, p.trend_sma))
        rsi = last(ind.rsi(c, p.rsi_period))
        atr = self.atr(bars)
        snap = {
            "close": close,
            "momentum": mom,
            "volatility": vol,
            f"sma_{p.trend_sma}": trend,
            "rsi": rsi,
        }
        if mom is None or vol is None or trend is None or rsi is None:
            return self.hold(symbol, context, bars, "indicators still in warm-up", snap)
        noise = vol * math.sqrt(p.lookback / ind.TRADING_DAYS_PER_YEAR)
        strength = abs(mom) / noise if noise > 0 else 0.0
        label = f"{p.lookback}-bar momentum (skip {p.skip}) {pct(mom)}"
        long = [
            Check(f"{label} (needs >= {pct(p.min_return)})", mom >= p.min_return),
            Check(
                f"close {fmt(close)} above SMA{p.trend_sma} {fmt(trend)}",
                close > trend,
            ),
            Check(f"RSI {fmt(rsi, 1)} below {p.rsi_overbought:g}", rsi < p.rsi_overbought),
        ]
        short = [
            Check(f"{label} (needs <= {pct(-p.min_return)})", mom <= -p.min_return),
            Check(
                f"close {fmt(close)} below SMA{p.trend_sma} {fmt(trend)}",
                close < trend,
            ),
            Check(f"RSI {fmt(rsi, 1)} above {p.rsi_oversold:g}", rsi > p.rsi_oversold),
        ]
        return self.signal_from(
            symbol,
            context,
            bars,
            long,
            short,
            atr=atr,
            confidence=min(1.0, strength / 3.0),
            indicators=snap,
        )
