"""Technical indicators as pure, vectorized functions.

Conventions
-----------
* Inputs are ``pandas.Series`` of floats indexed by bar timestamp in ascending
  order (one row per bar, no gaps inside the series). Outputs are aligned to the
  input index.
* **Causal**: the value at row *t* depends only on rows ``<= t``. Appending
  future rows never changes past values (enforced by tests for every function).
  Indicators that need "future" bars by definition (pivot points) report the
  value at the row where it becomes known, not where it occurred.
* **Warm-up** rows are ``NaN``; nothing is extrapolated or back-filled.
* Wilder smoothing (RSI, ATR, ADX) and EMAs are seeded with the simple average
  of the first ``n`` values, the convention used by Wilder and TA-Lib.
  Recursive indicators therefore depend on where the series starts; compare
  values only between series with the same start.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime

import numpy as np
import pandas as pd

from backend.core.calendar import NY

TRADING_DAYS_PER_YEAR = 252


def _check_window(n: int, name: str = "window") -> None:
    if isinstance(n, bool) or not isinstance(n, int) or n < 1:
        raise ValueError(f"{name} must be a positive integer, got {n!r}")


def _float(x: pd.Series) -> pd.Series:
    return x.astype(float)


def _seeded_recursive_values(values: np.ndarray, n: int, alpha: float) -> np.ndarray:
    """Array form of ``_seeded_recursive`` (no pandas objects on the hot path)."""
    _check_window(n)
    out = np.full(len(values), np.nan)
    valid = np.flatnonzero(~np.isnan(values))
    if len(valid):
        first = int(valid[0])
        if np.isnan(values[first:]).any():
            raise ValueError("input has NaN values after its first valid value (data gap)")
        if len(values) - first >= n:
            seed_at = first + n - 1
            seed = values[first : seed_at + 1].mean()
            tail = np.concatenate(([seed], values[seed_at + 1 :]))
            out[seed_at:] = pd.Series(tail).ewm(alpha=alpha, adjust=False).mean().to_numpy()
    return out


def _seeded_recursive(x: pd.Series, n: int, alpha: float, name: str | None = None) -> pd.Series:
    """y[s] = mean of the first n valid values; y[t] = alpha*x[t] + (1-alpha)*y[t-1].

    ``s`` is the n-th valid row. Leading NaNs are skipped; a NaN after the first
    valid value is a data gap and raises, because smoothing across it would invent
    values.
    """
    out = _seeded_recursive_values(x.to_numpy(dtype=float), n, alpha)
    return pd.Series(out, index=x.index, name=name if name is not None else x.name)


# -- moving averages ---------------------------------------------------------------


def sma(x: pd.Series, n: int) -> pd.Series:
    """Simple moving average; first value at row n-1."""
    _check_window(n)
    return _float(x).rolling(n, min_periods=n).mean()


def ema(x: pd.Series, n: int) -> pd.Series:
    """Exponential moving average, alpha = 2/(n+1), seeded with the SMA of the first n values."""
    return _seeded_recursive(_float(x), n, 2.0 / (n + 1))


def wilder_smooth(x: pd.Series, n: int) -> pd.Series:
    """Wilder's running average (RMA), alpha = 1/n, seeded with the first n values' mean."""
    return _seeded_recursive(_float(x), n, 1.0 / n)


# -- momentum ----------------------------------------------------------------------


def rsi(close: pd.Series, n: int = 14) -> pd.Series:
    """Wilder's Relative Strength Index (0-100); first value at row n.

    100 when there were no losses in the smoothing window, 50 when the price did
    not move at all.
    """
    _check_window(n)
    c = close.to_numpy(dtype=float)
    delta = np.concatenate(([np.nan], np.diff(c)))
    avg_gain = _seeded_recursive_values(np.clip(delta, 0, None), n, 1.0 / n)
    avg_loss = _seeded_recursive_values(np.clip(-delta, 0, None), n, 1.0 / n)
    with np.errstate(divide="ignore", invalid="ignore"):
        out = 100.0 - 100.0 / (1.0 + avg_gain / avg_loss)
    out = np.where(avg_loss != 0, out, 100.0)
    out = np.where((avg_loss == 0) & (avg_gain == 0), 50.0, out)
    out[np.isnan(avg_gain)] = np.nan
    return pd.Series(out, index=close.index, name="rsi")


def macd(close: pd.Series, fast: int = 12, slow: int = 26, signal: int = 9) -> pd.DataFrame:
    """MACD line (EMA fast - EMA slow), its signal line (EMA of the line) and histogram.

    The line starts at row slow-1, the signal and histogram at row slow+signal-2.
    """
    _check_window(fast, "fast")
    _check_window(slow, "slow")
    _check_window(signal, "signal")
    if fast >= slow:
        raise ValueError("fast must be shorter than slow")
    line = ema(close, fast) - ema(close, slow)
    sig = ema(line, signal)
    return pd.DataFrame({"macd": line, "signal": sig, "histogram": line - sig})


def rate_of_change(close: pd.Series, n: int) -> pd.Series:
    """Fractional change over n bars: close[t] / close[t-n] - 1."""
    _check_window(n)
    c = _float(close)
    return (c / c.shift(n) - 1.0).rename("roc")


def zscore(close: pd.Series, n: int) -> pd.Series:
    """(close - SMA(n)) / population std over n bars; 0 when the window is flat."""
    _check_window(n)
    c = _float(close)
    mean = c.rolling(n, min_periods=n).mean()
    std = c.rolling(n, min_periods=n).std(ddof=0)
    flat = std <= 1e-12 * mean.abs()
    out = (c - mean) / std.where(~flat)
    return out.where(~flat, 0.0).where(mean.notna()).rename("zscore")


# -- volatility --------------------------------------------------------------------


def bollinger(close: pd.Series, n: int = 20, k: float = 2.0) -> pd.DataFrame:
    """Bollinger Bands: SMA(n) +/- k population standard deviations.

    ``percent_b`` = position of close inside the bands (0 = lower, 1 = upper; 0.5
    when the bands have zero width). ``bandwidth`` = (upper - lower) / middle.
    """
    _check_window(n)
    if not k > 0:
        raise ValueError("k must be positive")
    c = _float(close)
    roll = c.rolling(n, min_periods=n)
    mid = roll.mean().to_numpy()
    std = roll.std(ddof=0).to_numpy()
    warm = np.isnan(mid)
    with np.errstate(invalid="ignore"):
        std = np.where(std > 1e-12 * np.abs(mid), std, 0.0)
    std[warm] = np.nan
    upper, lower = mid + k * std, mid - k * std
    width = upper - lower
    with np.errstate(divide="ignore", invalid="ignore"):
        pct_b = np.where(width > 0, (c.to_numpy() - lower) / width, 0.5)
        bandwidth = width / mid
    pct_b[warm] = np.nan
    return pd.DataFrame(
        {
            "middle": mid,
            "upper": upper,
            "lower": lower,
            "percent_b": pct_b,
            "bandwidth": bandwidth,
        },
        index=close.index,
    )


def _true_range_values(high: np.ndarray, low: np.ndarray, close: np.ndarray) -> np.ndarray:
    prev = np.concatenate(([np.nan], close[:-1]))
    with np.errstate(invalid="ignore"):
        tr = np.fmax(np.fmax(high - low, np.abs(high - prev)), np.abs(low - prev))
    tr[np.isnan(prev)] = np.nan
    return tr


def true_range(high: pd.Series, low: pd.Series, close: pd.Series) -> pd.Series:
    """max(high-low, |high-prev close|, |low-prev close|); NaN on the first row."""
    tr = _true_range_values(
        high.to_numpy(dtype=float), low.to_numpy(dtype=float), close.to_numpy(dtype=float)
    )
    return pd.Series(tr, index=close.index, name="true_range")


def atr(high: pd.Series, low: pd.Series, close: pd.Series, n: int = 14) -> pd.Series:
    """Wilder's Average True Range; first value at row n."""
    return wilder_smooth(true_range(high, low, close), n).rename("atr")


def adx(high: pd.Series, low: pd.Series, close: pd.Series, n: int = 14) -> pd.DataFrame:
    """Wilder's Average Directional Index with +DI and -DI.

    +DI/-DI start at row n, ADX at row 2n-1. DX is 0 when there was no
    directional movement at all.
    """
    _check_window(n)
    h, lo, c = (s.to_numpy(dtype=float) for s in (high, low, close))
    up = np.concatenate(([np.nan], np.diff(h)))
    down = np.concatenate(([np.nan], -np.diff(lo)))
    with np.errstate(invalid="ignore", divide="ignore"):
        plus_dm = np.where((up > down) & (up > 0), up, 0.0)
        minus_dm = np.where((down > up) & (down > 0), down, 0.0)
        plus_dm[np.isnan(up)] = np.nan
        minus_dm[np.isnan(down)] = np.nan
        alpha = 1.0 / n
        tr_s = _seeded_recursive_values(_true_range_values(h, lo, c), n, alpha)
        plus_di = np.where(
            tr_s != 0, 100.0 * _seeded_recursive_values(plus_dm, n, alpha) / tr_s, 0.0
        )
        minus_di = np.where(
            tr_s != 0, 100.0 * _seeded_recursive_values(minus_dm, n, alpha) / tr_s, 0.0
        )
        di_sum = plus_di + minus_di
        dx = np.where(di_sum != 0, 100.0 * np.abs(plus_di - minus_di) / di_sum, 0.0)
    warm = np.isnan(tr_s)
    plus_di[warm] = np.nan
    minus_di[warm] = np.nan
    dx[warm] = np.nan
    return pd.DataFrame(
        {"adx": _seeded_recursive_values(dx, n, alpha), "plus_di": plus_di, "minus_di": minus_di},
        index=close.index,
    )


def realized_volatility(
    close: pd.Series, n: int = 20, periods_per_year: int = TRADING_DAYS_PER_YEAR
) -> pd.Series:
    """Annualized sample standard deviation of log returns over n bars."""
    _check_window(n)
    if n < 2:
        raise ValueError("realized volatility needs a window of at least 2")
    log_ret = np.log(_float(close)).diff()
    vol = log_ret.rolling(n, min_periods=n).std(ddof=1) * math.sqrt(periods_per_year)
    return vol.rename("realized_volatility")


# -- volume ------------------------------------------------------------------------


def typical_price(high: pd.Series, low: pd.Series, close: pd.Series) -> pd.Series:
    return ((_float(high) + _float(low) + _float(close)) / 3.0).rename("typical_price")


def session_dates(index: pd.DatetimeIndex) -> pd.Series:
    """New York session date of each (UTC) timestamp, for grouping intraday bars."""
    if index.tz is None:
        raise ValueError("index must be timezone-aware")
    return pd.Series(index.tz_convert(NY).date, index=index)


def session_vwap(high: pd.Series, low: pd.Series, close: pd.Series, volume: pd.Series) -> pd.Series:
    """Intraday VWAP from typical price, reset at each New York session.

    NaN until the session has traded volume.
    """
    tp = typical_price(high, low, close)
    vol = _float(volume)
    keys = session_dates(tp.index)
    cum_pv = (tp * vol).groupby(keys).cumsum()
    cum_v = vol.groupby(keys).cumsum()
    return (cum_pv / cum_v.where(cum_v > 0)).rename("vwap")


def rolling_vwap(
    high: pd.Series,
    low: pd.Series,
    close: pd.Series,
    volume: pd.Series,
    n: int = 20,
    bar_vwap: pd.Series | None = None,
) -> pd.Series:
    """Volume-weighted average price over the last n bars (for daily bars).

    Uses each bar's own VWAP where the provider supplied one, otherwise the
    bar's typical price.
    """
    _check_window(n)
    price = typical_price(high, low, close)
    if bar_vwap is not None:
        price = _float(bar_vwap).fillna(price)
    vol = _float(volume)
    pv = (price * vol).rolling(n, min_periods=n).sum()
    v = vol.rolling(n, min_periods=n).sum()
    return (pv / v.where(v > 0)).rename("rolling_vwap")


def relative_volume(volume: pd.Series, n: int = 20) -> pd.Series:
    """Volume divided by the average volume of the previous n bars (current bar excluded)."""
    _check_window(n)
    vol = _float(volume)
    avg = vol.shift(1).rolling(n, min_periods=n).mean()
    return (vol / avg.where(avg > 0)).rename("relative_volume")


def obv(close: pd.Series, volume: pd.Series) -> pd.Series:
    """On-balance volume, starting at 0 on the first row."""
    direction = np.sign(_float(close).diff()).fillna(0.0)
    return (direction * _float(volume)).cumsum().rename("obv")


# -- relative strength -------------------------------------------------------------


def relative_strength(close: pd.Series, benchmark: pd.Series, n: int = 63) -> pd.DataFrame:
    """Performance relative to a benchmark.

    ``rs_line`` = close / benchmark close; ``rs_return`` = the symbol's n-bar
    return relative to the benchmark's: (1 + r_symbol) / (1 + r_benchmark) - 1.
    The benchmark is aligned on the symbol's timestamps; a missing benchmark bar
    gives NaN, never a forward-filled value.
    """
    _check_window(n)
    c = _float(close)
    b = _float(benchmark).reindex(c.index)
    return pd.DataFrame({"rs_line": c / b, "rs_return": (c / c.shift(n)) / (b / b.shift(n)) - 1.0})


# -- trend and breakouts -----------------------------------------------------------


def crossover(a: pd.Series, b: pd.Series) -> pd.Series:
    """True on rows where ``a`` moves from at-or-below ``b`` to above it."""
    above = a > b
    prev_at_or_below = (a.shift(1) <= b.shift(1)) & a.shift(1).notna() & b.shift(1).notna()
    return (above & prev_at_or_below).rename("crossover")


def crossunder(a: pd.Series, b: pd.Series) -> pd.Series:
    """True on rows where ``a`` moves from at-or-above ``b`` to below it."""
    below = a < b
    prev_at_or_above = (a.shift(1) >= b.shift(1)) & a.shift(1).notna() & b.shift(1).notna()
    return (below & prev_at_or_above).rename("crossunder")


def trend_direction(
    close: pd.Series, fast: int = 50, slow: int = 200, slope_window: int = 20
) -> pd.Series:
    """+1 uptrend, -1 downtrend, 0 neither; NaN during warm-up.

    Uptrend: close above SMA(slow), SMA(fast) above SMA(slow) and SMA(fast)
    rising over ``slope_window`` bars. Downtrend is the mirror image.
    """
    _check_window(fast, "fast")
    _check_window(slow, "slow")
    _check_window(slope_window, "slope_window")
    if fast >= slow:
        raise ValueError("fast must be shorter than slow")
    c = _float(close)
    f = sma(c, fast).to_numpy()
    s = sma(c, slow).to_numpy()
    cv = c.to_numpy()
    slope = np.full(len(f), np.nan)
    slope[slope_window:] = f[slope_window:] - f[:-slope_window]
    with np.errstate(invalid="ignore"):
        up = (cv > s) & (f > s) & (slope > 0)
        down = (cv < s) & (f < s) & (slope < 0)
    out = np.where(up, 1.0, np.where(down, -1.0, 0.0))
    out[np.isnan(s) | np.isnan(slope)] = np.nan
    return pd.Series(out, index=c.index, name="trend")


def donchian(high: pd.Series, low: pd.Series, n: int = 20) -> pd.DataFrame:
    """Highest high / lowest low of the previous n bars (the current bar excluded)."""
    _check_window(n)
    upper = _float(high).shift(1).rolling(n, min_periods=n).max()
    lower = _float(low).shift(1).rolling(n, min_periods=n).min()
    return pd.DataFrame({"upper": upper, "lower": lower, "middle": (upper + lower) / 2.0})


def breakouts(high: pd.Series, low: pd.Series, close: pd.Series, n: int = 20) -> pd.DataFrame:
    """Close above the prior n-bar high (breakout) or below the prior n-bar low (breakdown)."""
    ch = donchian(high, low, n)
    c = _float(close)
    ch["breakout_up"] = (c > ch["upper"]) & ch["upper"].notna()
    ch["breakout_down"] = (c < ch["lower"]) & ch["lower"].notna()
    return ch


# -- support and resistance --------------------------------------------------------


def pivot_points(high: pd.Series, low: pd.Series, k: int = 5) -> pd.DataFrame:
    """Swing highs/lows, reported on the row where they are *confirmed*.

    Bar ``t`` is a pivot high when its high is >= the k highs before it and > the
    k highs after it (pivot low: mirror image). That is only known after bar
    ``t+k`` closes, so the pivot price is placed on row ``t+k``. Placing it on
    row ``t`` would leak k bars of future information.
    """
    _check_window(k, "k")
    h, low_ = _float(high), _float(low)
    center_h, center_l = h.shift(k), low_.shift(k)
    left_max = h.shift(k + 1).rolling(k, min_periods=k).max()
    right_max = h.rolling(k, min_periods=k).max()
    left_min = low_.shift(k + 1).rolling(k, min_periods=k).min()
    right_min = low_.rolling(k, min_periods=k).min()
    is_high = (center_h >= left_max) & (center_h > right_max)
    is_low = (center_l <= left_min) & (center_l < right_min)
    return pd.DataFrame(
        {"pivot_high": center_h.where(is_high), "pivot_low": center_l.where(is_low)}
    )


@dataclass(frozen=True)
class PriceLevel:
    price: float
    touches: int
    last_confirmed: datetime


@dataclass(frozen=True)
class SupportResistance:
    levels: tuple[PriceLevel, ...]
    support: float | None
    resistance: float | None


def support_resistance(
    high: pd.Series,
    low: pd.Series,
    close: pd.Series,
    *,
    k: int = 5,
    lookback: int = 120,
    tolerance: float = 0.015,
    min_touches: int = 2,
) -> SupportResistance:
    """Support/resistance levels as of the last row, by clustering confirmed pivots.

    Pivots confirmed within the last ``lookback`` rows are sorted by price and
    grouped while each price is within ``tolerance`` (relative) of the group's
    mean. A group with at least ``min_touches`` pivots is a level. ``support`` is
    the highest level below the last close, ``resistance`` the lowest above it.
    """
    _check_window(lookback, "lookback")
    _check_window(min_touches, "min_touches")
    if not 0 < tolerance < 1:
        raise ValueError("tolerance must be between 0 and 1")
    piv = pivot_points(high, low, k).iloc[-lookback:]
    points: list[tuple[float, datetime]] = []
    for col in ("pivot_high", "pivot_low"):
        s = piv[col].dropna()
        points.extend((float(p), ts.to_pydatetime()) for ts, p in s.items())
    points.sort()
    clusters: list[list[tuple[float, datetime]]] = []
    for price, ts in points:
        if clusters:
            current = clusters[-1]
            mean = sum(p for p, _ in current) / len(current)
            if abs(price - mean) <= tolerance * mean:
                current.append((price, ts))
                continue
        clusters.append([(price, ts)])
    levels = tuple(
        PriceLevel(
            price=sum(p for p, _ in c) / len(c),
            touches=len(c),
            last_confirmed=max(ts for _, ts in c),
        )
        for c in clusters
        if len(c) >= min_touches
    )
    last = float(close.iloc[-1]) if len(close) else math.nan
    below = [lv.price for lv in levels if lv.price < last]
    above = [lv.price for lv in levels if lv.price > last]
    return SupportResistance(
        levels=levels,
        support=max(below) if below else None,
        resistance=min(above) if above else None,
    )


# -- snapshot ----------------------------------------------------------------------


def _last(x: pd.Series) -> float | None:
    if len(x) == 0:
        return None
    value = x.iloc[-1]
    if value is None or (isinstance(value, float) and math.isnan(value)):
        return None
    return float(value)


def indicator_snapshot(bars: pd.DataFrame, benchmark_close: pd.Series | None = None) -> dict:
    """Latest values of the standard indicator set for a daily bar frame.

    ``bars`` needs open/high/low/close/volume columns (vwap optional). Values
    still in warm-up are ``None``.
    """
    h, low_, c, v = bars["high"], bars["low"], bars["close"], bars["volume"]
    m = macd(c)
    bb = bollinger(c)
    dx = adx(h, low_, c)
    dc = donchian(h, low_)
    sr = support_resistance(h, low_, c) if len(c) else None
    out: dict[str, float | None] = {
        "close": _last(c),
        "sma_20": _last(sma(c, 20)),
        "sma_50": _last(sma(c, 50)),
        "sma_200": _last(sma(c, 200)),
        "ema_12": _last(ema(c, 12)),
        "ema_26": _last(ema(c, 26)),
        "rsi_14": _last(rsi(c, 14)),
        "macd": _last(m["macd"]),
        "macd_signal": _last(m["signal"]),
        "macd_histogram": _last(m["histogram"]),
        "bollinger_upper": _last(bb["upper"]),
        "bollinger_lower": _last(bb["lower"]),
        "bollinger_percent_b": _last(bb["percent_b"]),
        "atr_14": _last(atr(h, low_, c, 14)),
        "adx_14": _last(dx["adx"]),
        "plus_di_14": _last(dx["plus_di"]),
        "minus_di_14": _last(dx["minus_di"]),
        "realized_volatility_20": _last(realized_volatility(c, 20)),
        "relative_volume_20": _last(relative_volume(v, 20)),
        "obv": _last(obv(c, v)),
        "rolling_vwap_20": _last(
            rolling_vwap(h, low_, c, v, 20, bars["vwap"] if "vwap" in bars else None)
        ),
        "donchian_upper_20": _last(dc["upper"]),
        "donchian_lower_20": _last(dc["lower"]),
        "trend": _last(trend_direction(c)),
        "roc_63": _last(rate_of_change(c, 63)),
        "support": sr.support if sr else None,
        "resistance": sr.resistance if sr else None,
    }
    if benchmark_close is not None:
        out["relative_strength_63"] = _last(relative_strength(c, benchmark_close, 63)["rs_return"])
    return out
