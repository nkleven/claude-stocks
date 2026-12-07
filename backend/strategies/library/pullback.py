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


class PullbackParams(FixedTargetParams):
    fast: int = Field(default=50, ge=10, le=200)  # trend average
    slow: int = Field(default=200, ge=50, le=400)
    pullback_ema: int = Field(default=20, ge=5, le=100)
    swing_lookback: int = Field(default=10, ge=3, le=60)
    min_pullback_atr: float = Field(default=1.0, ge=0.25, le=10)
    max_pullback_atr: float = Field(default=4.0, ge=0.5, le=20)
    ema_tolerance: float = Field(default=0.01, ge=0, le=0.1)  # low within 1% of the EMA
    rsi_period: int = Field(default=14, ge=2, le=50)
    rsi_min: float = Field(default=35.0, ge=5, le=60)
    rsi_max: float = Field(default=60.0, ge=40, le=95)
    stop_atr: float = Field(default=2.0, ge=0.5, le=10.0)

    _fast_slow = model_validator(mode="after")(check_fast_slow)

    @model_validator(mode="after")
    def _bands(self):
        if self.min_pullback_atr >= self.max_pullback_atr:
            raise ValueError("min_pullback_atr must be below max_pullback_atr")
        if self.rsi_min >= self.rsi_max:
            raise ValueError("rsi_min must be below rsi_max")
        return self


class PullbackStrategy(Strategy):
    """Pullback continuation: buy a resumption after a shallow dip in an uptrend.

    BUY when all hold on the last *completed* daily bar:

    * uptrend: close above SMA(fast) and SMA(fast) above SMA(slow);
    * pullback: the close is between ``min_pullback_atr`` and ``max_pullback_atr``
      ATRs below the highest high of the last ``swing_lookback`` bars, and a low
      in that window came within ``ema_tolerance`` of EMA(pullback_ema);
    * momentum reset: RSI between ``rsi_min`` and ``rsi_max`` (not collapsing);
    * resumption: the close is above the previous bar's high.

    SELL (a bearish/exit signal; shorting stays disabled) when the trend has
    broken: close below SMA(fast), SMA(fast) below SMA(slow) and a close below
    the previous low. Confidence is the depth of the trend (SMA(fast) over
    SMA(slow) - 1, scaled to 1 at +10 %): a heuristic, not a probability.
    """

    name = "pullback"
    version = "1"
    description = "Buy the resumption of an uptrend after a shallow pullback to its EMA."
    Params = PullbackParams
    params: PullbackParams

    @property
    def required_bars(self) -> int:
        p = self.params
        return max(p.slow, p.pullback_ema + p.swing_lookback, p.rsi_period + 1, p.atr_period + 1)

    def evaluate(self, symbol: str, bars: pd.DataFrame, context: MarketContext) -> Signal:
        p = self.params
        h, low, c = (bars[k].astype(float) for k in ("high", "low", "close"))
        close = float(c.iloc[-1])
        fast, slow = last(ind.sma(c, p.fast)), last(ind.sma(c, p.slow))
        ema = ind.ema(c, p.pullback_ema)
        rsi = last(ind.rsi(c, p.rsi_period))
        atr = self.atr(bars)
        swing_high = float(h.iloc[-p.swing_lookback :].max())
        prev_high, prev_low = float(h.iloc[-2]), float(low.iloc[-2])
        window_lows = low.iloc[-p.swing_lookback :]
        window_ema = ema.iloc[-p.swing_lookback :]
        touched = bool((window_lows <= window_ema * (1 + p.ema_tolerance)).any())
        depth = (swing_high - close) / atr if atr and atr > 0 else None
        snap = {
            "close": close,
            f"sma_{p.fast}": fast,
            f"sma_{p.slow}": slow,
            f"ema_{p.pullback_ema}": last(ema),
            "rsi": rsi,
            "swing_high": swing_high,
            "pullback_atr": depth,
            "prev_high": prev_high,
        }
        if fast is None or slow is None or rsi is None or depth is None:
            return self.hold(symbol, context, bars, "indicators still in warm-up", snap)
        long = [
            Check(
                f"uptrend: close {fmt(close)} > SMA{p.fast} {fmt(fast)} > SMA{p.slow} {fmt(slow)}",
                close > fast > slow,
            ),
            Check(
                f"pullback {fmt(depth, 2)} ATR below the {p.swing_lookback}-bar high "
                f"(needs {p.min_pullback_atr:g}-{p.max_pullback_atr:g})",
                p.min_pullback_atr <= depth <= p.max_pullback_atr,
            ),
            Check(f"a low reached EMA{p.pullback_ema} within the window", touched),
            Check(
                f"RSI {fmt(rsi, 1)} within {p.rsi_min:g}-{p.rsi_max:g}",
                p.rsi_min <= rsi <= p.rsi_max,
            ),
            Check(
                f"close {fmt(close)} above the previous high {fmt(prev_high)}", close > prev_high
            ),
        ]
        short = [
            Check(f"close {fmt(close)} below SMA{p.fast} {fmt(fast)}", close < fast),
            Check(f"SMA{p.fast} {fmt(fast)} below SMA{p.slow} {fmt(slow)}", fast < slow),
            Check(f"close {fmt(close)} below the previous low {fmt(prev_low)}", close < prev_low),
        ]
        confidence = max(0.0, min(1.0, (fast / slow - 1) / 0.10))
        return self.signal_from(
            symbol,
            context,
            bars,
            long,
            short,
            atr=atr,
            confidence=confidence,
            indicators=snap,
        )
