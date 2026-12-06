"""Prediction targets and their labels.

Every label describes what happens *after* the decision at row *t*, trading at
the next bar's open as the backtester and paper trading do. Each label records
when its window ends (``label_end``: the bar whose close completes it) and when
that bar became available, so training can purge rows whose label overlaps the
validation period and never uses a label that was not yet known.

Targets (h = horizon in bars):

* ``direction`` (classification): 1 if close[t+h] > open[t+1], else 0.
* ``volatility`` (regression): log of the standard deviation of the daily log
  returns over bars t+1..t+h (h >= 2).
* ``trend`` (classification): 1 if the move from open[t+1] to close[t+h] has the
  same sign as the trailing 20-bar return (continuation), 0 if it reverses.
  Rows with a flat trailing return are dropped.
* ``momentum`` (regression): the move from open[t+1] to close[t+h] divided by
  the trailing 20-bar volatility x sqrt(h): a risk-adjusted forward return.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

import numpy as np
import pandas as pd

TREND_LOOKBACK = 20


class Target(StrEnum):
    DIRECTION = "direction"
    VOLATILITY = "volatility"
    TREND = "trend"
    MOMENTUM = "momentum"


@dataclass(frozen=True)
class TargetInfo:
    kind: str  # classification | regression
    description: str
    output: str  # what a prediction means


TARGETS: dict[Target, TargetInfo] = {
    Target.DIRECTION: TargetInfo(
        "classification",
        "close after h sessions above the next open",
        "probability that the close h sessions ahead is above the next open",
    ),
    Target.VOLATILITY: TargetInfo(
        "regression",
        "log standard deviation of daily log returns over the next h sessions",
        "expected daily volatility (standard deviation of daily log returns) over the "
        "next h sessions",
    ),
    Target.TREND: TargetInfo(
        "classification",
        "next h sessions move in the direction of the trailing 20-session return",
        "probability that the trailing 20-session trend continues over the next h sessions "
        "(1 - p: probability of a reversal)",
    ),
    Target.MOMENTUM: TargetInfo(
        "regression",
        "next-h-session return over trailing volatility x sqrt(h)",
        "expected risk-adjusted return over the next h sessions (return / (20-session "
        "volatility x sqrt(h)))",
    ),
}


def parse_target(value: str) -> Target:
    try:
        return Target(value)
    except ValueError:
        raise ValueError(
            f"unknown target {value!r} (known: {', '.join(t.value for t in Target)})"
        ) from None


def check_horizon(target: Target, horizon: int) -> None:
    low = 2 if target is Target.VOLATILITY else 1
    if isinstance(horizon, bool) or not isinstance(horizon, int) or not low <= horizon <= 126:
        raise ValueError(f"horizon for {target.value} must be between {low} and 126 sessions")


def make_labels(bars: pd.DataFrame, target: Target, horizon: int) -> pd.DataFrame:
    """Labels for every row of one symbol's bars: columns ``y``, ``label_end`` and
    ``label_available_at``. Rows whose window runs past the data are NaN/NaT."""
    check_horizon(target, horizon)
    n = len(bars)
    o = bars["open"].to_numpy(dtype=float)
    c = bars["close"].to_numpy(dtype=float)
    index = pd.DatetimeIndex(bars.index)
    available = pd.DatetimeIndex(pd.to_datetime(bars["available_at"], utc=True))

    y = np.full(n, np.nan)
    end_pos = np.arange(n) + horizon
    complete = end_pos < n
    rows = np.flatnonzero(complete)
    if len(rows):
        entry = o[rows + 1]
        exit_ = c[rows + horizon]
        move = np.log(exit_ / entry)
        logc = np.log(c)
        if target is Target.DIRECTION:
            y[rows] = (move > 0).astype(float)
        elif target is Target.VOLATILITY:
            r = np.diff(logc, prepend=np.nan)
            windows = np.lib.stride_tricks.sliding_window_view(r[1:], horizon)
            # windows[k] covers r[k+1 .. k+horizon]: the returns after row k.
            std = windows[rows].std(axis=1, ddof=1)
            y[rows] = np.where(std > 0, np.log(np.where(std > 0, std, 1.0)), np.nan)
        elif target is Target.TREND:
            past = np.full(n, np.nan)
            past[TREND_LOOKBACK:] = logc[TREND_LOOKBACK:] - logc[:-TREND_LOOKBACK]
            sign = np.sign(past[rows])
            ok = np.isfinite(sign) & (sign != 0)
            y[rows[ok]] = (sign[ok] * move[ok] > 0).astype(float)
        elif target is Target.MOMENTUM:
            r = pd.Series(np.diff(logc, prepend=np.nan))
            vol = r.rolling(TREND_LOOKBACK, min_periods=TREND_LOOKBACK).std(ddof=1).to_numpy()
            scale = vol[rows] * np.sqrt(horizon)
            ok = np.isfinite(scale) & (scale > 0)
            y[rows[ok]] = move[ok] / scale[ok]
        else:  # pragma: no cover - exhaustive
            raise ValueError(target)

    label_end = pd.Series(pd.NaT, index=index, dtype="datetime64[ns, UTC]")
    label_available = pd.Series(pd.NaT, index=index, dtype="datetime64[ns, UTC]")
    if len(rows):
        label_end.iloc[rows] = index[rows + horizon].tz_convert("UTC")
        label_available.iloc[rows] = available[rows + horizon]
    label_end[np.isnan(y)] = pd.NaT
    label_available[np.isnan(y)] = pd.NaT
    return pd.DataFrame(
        {"y": y, "label_end": label_end, "label_available_at": label_available}, index=index
    )
