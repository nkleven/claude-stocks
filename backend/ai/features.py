"""Point-in-time feature store.

Feature sets are versioned. Every feature is a pure function of a fixed window
of bars ending at the row it describes (at most ``LOOKBACK_BARS`` rows), so:

* the value at row *t* never depends on later rows (causal), and
* it does not depend on where the loaded history starts either: training (full
  history) and prediction (the most recent ``LOOKBACK_BARS`` rows) compute
  identical values. No recursive smoothing (EMA, Wilder) is used for this reason.

A feature row becomes known at its bar's ``available_at``. Sentiment features
(``tech-sent-v1``) use only articles whose ``available_at`` is at or before that
time. Rows are cut at ``as_of`` *before* anything is computed, so even a
non-causal feature could not see data that did not exist yet.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime

import numpy as np
import pandas as pd

FEATURE_SETS: dict[str, tuple[str, ...]] = {}

TECHNICAL_FEATURES = (
    "ret_1",
    "ret_5",
    "ret_10",
    "ret_20",
    "ret_60",
    "vol_10",
    "vol_20",
    "vol_60",
    "vol_ratio_10_60",
    "rsi_14",
    "dist_sma_20",
    "dist_sma_50",
    "sma_20_50",
    "atr_14_pct",
    "range_pct",
    "close_location",
    "gap",
    "volume_z_20",
    "drawdown_60",
    "up_frac_10",
)
SENTIMENT_FEATURES = ("sent_score", "sent_count")

FEATURE_SETS["tech-v1"] = TECHNICAL_FEATURES
FEATURE_SETS["tech-sent-v1"] = TECHNICAL_FEATURES + SENTIMENT_FEATURES

# Longest window any feature uses (ret_60 needs 61 closes).
LOOKBACK_BARS = 61

DESCRIPTIONS = {
    "ret_1": "log return over the last bar",
    "ret_5": "log return over the last 5 bars",
    "ret_10": "log return over the last 10 bars",
    "ret_20": "log return over the last 20 bars",
    "ret_60": "log return over the last 60 bars",
    "vol_10": "standard deviation of daily log returns, last 10 bars",
    "vol_20": "standard deviation of daily log returns, last 20 bars",
    "vol_60": "standard deviation of daily log returns, last 60 bars",
    "vol_ratio_10_60": "vol_10 / vol_60 (volatility regime)",
    "rsi_14": "14-bar RSI from simple averages, rescaled to [-1, 1]",
    "dist_sma_20": "close / 20-bar simple moving average - 1",
    "dist_sma_50": "close / 50-bar simple moving average - 1",
    "sma_20_50": "20-bar SMA / 50-bar SMA - 1",
    "atr_14_pct": "14-bar mean true range / close",
    "range_pct": "(high - low) / close of the last bar",
    "close_location": "where the close sits in the bar's range, -0.5 (low) to 0.5 (high)",
    "gap": "log(open / previous close)",
    "volume_z_20": "z-score of log volume against the last 20 bars",
    "drawdown_60": "close / highest close of the last 60 bars - 1",
    "up_frac_10": "share of the last 10 bars that closed up",
    "sent_score": "time-decayed mean news sentiment over the lookback window, -1 to 1",
    "sent_count": "log(1 + number of news articles in the lookback window)",
}


def feature_names(feature_set: str) -> tuple[str, ...]:
    try:
        return FEATURE_SETS[feature_set]
    except KeyError:
        raise ValueError(
            f"unknown feature set {feature_set!r} (known: {', '.join(sorted(FEATURE_SETS))})"
        ) from None


def _rolling_std(x: pd.Series, n: int) -> pd.Series:
    return x.rolling(n, min_periods=n).std(ddof=1)


def technical_features(bars: pd.DataFrame) -> pd.DataFrame:
    """Features for every row of one symbol's bars (ascending, unique timestamps).

    Rows without enough history are NaN. Values are computed from fixed windows
    only (see the module docstring).
    """
    o = bars["open"].astype(float)
    h = bars["high"].astype(float)
    lo = bars["low"].astype(float)
    c = bars["close"].astype(float)
    v = bars["volume"].astype(float)
    logc = np.log(c)
    r = logc.diff()
    out = pd.DataFrame(index=bars.index)
    for n in (1, 5, 10, 20, 60):
        out[f"ret_{n}"] = logc - logc.shift(n)
    for n in (10, 20, 60):
        out[f"vol_{n}"] = _rolling_std(r, n)
    out["vol_ratio_10_60"] = out["vol_10"] / out["vol_60"].replace(0.0, np.nan)

    gain = r.clip(lower=0).rolling(14, min_periods=14).mean()
    loss = (-r.clip(upper=0)).rolling(14, min_periods=14).mean()
    total = gain + loss
    # Cutler's RSI (simple averages) in [-1, 1]; 0 when the window has no movement.
    out["rsi_14"] = ((gain - loss) / total.replace(0.0, np.nan)).where(total != 0, 0.0)
    out.loc[gain.isna(), "rsi_14"] = np.nan

    sma20 = c.rolling(20, min_periods=20).mean()
    sma50 = c.rolling(50, min_periods=50).mean()
    out["dist_sma_20"] = c / sma20 - 1
    out["dist_sma_50"] = c / sma50 - 1
    out["sma_20_50"] = sma20 / sma50 - 1

    prev_c = c.shift(1)
    tr = pd.concat([h - lo, (h - prev_c).abs(), (lo - prev_c).abs()], axis=1).max(
        axis=1, skipna=False
    )
    out["atr_14_pct"] = tr.rolling(14, min_periods=14).mean() / c
    out["range_pct"] = (h - lo) / c
    rng = h - lo
    out["close_location"] = ((c - lo) / rng.replace(0.0, np.nan) - 0.5).where(rng > 0, 0.0)
    out["gap"] = np.log(o / prev_c)

    logv = np.log1p(v.clip(lower=0))
    mean_v = logv.rolling(20, min_periods=20).mean()
    std_v = _rolling_std(logv, 20)
    out["volume_z_20"] = ((logv - mean_v) / std_v.replace(0.0, np.nan)).where(std_v != 0, 0.0)
    out.loc[mean_v.isna(), "volume_z_20"] = np.nan

    out["drawdown_60"] = c / c.rolling(60, min_periods=60).max() - 1
    up = (r > 0).astype(float).where(r.notna())
    out["up_frac_10"] = up.rolling(10, min_periods=10).mean()
    return out[list(TECHNICAL_FEATURES)]


@dataclass(frozen=True)
class ArticleScores:
    """Scored news for one symbol: availability times (UTC, ascending) and scores."""

    available_at: pd.DatetimeIndex
    scores: np.ndarray

    @classmethod
    def empty(cls) -> ArticleScores:
        return cls(pd.DatetimeIndex([], tz="UTC"), np.array([], dtype=float))

    @classmethod
    def from_pairs(cls, pairs: list[tuple[datetime, float]]) -> ArticleScores:
        if not pairs:
            return cls.empty()
        pairs = sorted(pairs, key=lambda p: p[0])
        index = pd.DatetimeIndex([p[0] for p in pairs]).tz_convert("UTC")
        return cls(index, np.array([p[1] for p in pairs], dtype=float))


def sentiment_features(
    known_at: pd.DatetimeIndex,
    articles: ArticleScores,
    *,
    lookback_hours: float,
    half_life_hours: float,
) -> pd.DataFrame:
    """For each time in ``known_at``: the exponentially time-decayed mean score of
    the articles available in ``(t - lookback, t]`` and log(1 + their count).

    A row with no articles has score 0 (neutral) and count 0.
    """
    times = pd.DatetimeIndex(known_at).tz_convert("UTC").as_unit("ns").asi8
    stamps = pd.DatetimeIndex(articles.available_at).as_unit("ns").asi8
    lookback_ns = int(lookback_hours * 3600e9)
    hi = np.searchsorted(stamps, times, side="right")
    lo = np.searchsorted(stamps, times - lookback_ns, side="right")
    score = np.zeros(len(times))
    count = np.zeros(len(times))
    decay = np.log(2) / (half_life_hours * 3600e9)
    for i, (a, b) in enumerate(zip(lo, hi, strict=True)):
        if b <= a:
            continue
        w = np.exp(-decay * (times[i] - stamps[a:b]))
        score[i] = float(np.dot(w, articles.scores[a:b]) / w.sum())
        count[i] = b - a
    return pd.DataFrame(
        {"sent_score": score, "sent_count": np.log1p(count)},
        index=pd.DatetimeIndex(known_at),
    )


def symbol_features(
    bars: pd.DataFrame,
    feature_set: str,
    *,
    articles: ArticleScores | None = None,
    lookback_hours: float = 72.0,
    half_life_hours: float = 24.0,
) -> pd.DataFrame:
    """Features of one symbol with an ``available_at`` column (when each row is known)."""
    names = feature_names(feature_set)
    out = technical_features(bars)
    known_at = pd.DatetimeIndex(pd.to_datetime(bars["available_at"], utc=True))
    if "sent_score" in names:
        sent = sentiment_features(
            known_at,
            articles or ArticleScores.empty(),
            lookback_hours=lookback_hours,
            half_life_hours=half_life_hours,
        )
        out["sent_score"] = sent["sent_score"].to_numpy()
        out["sent_count"] = sent["sent_count"].to_numpy()
    out = out[list(names)]
    out.insert(0, "available_at", known_at)
    return out


class FeatureStore:
    """Versioned features over point-in-time bar histories.

    ``frames`` maps symbols to bars with an ``available_at`` column, as loaded
    from the database. ``panel`` computes every row (training); ``latest``
    computes the most recent row known at ``as_of`` (prediction) from only the
    rows available then.
    """

    def __init__(
        self,
        frames: Mapping[str, pd.DataFrame],
        feature_set: str,
        *,
        articles: Mapping[str, ArticleScores] | None = None,
        lookback_hours: float = 72.0,
        half_life_hours: float = 24.0,
    ):
        self.feature_set = feature_set
        self.names = feature_names(feature_set)
        self.frames = dict(frames)
        self.articles = dict(articles or {})
        self.lookback_hours = lookback_hours
        self.half_life_hours = half_life_hours

    def _features(self, symbol: str, bars: pd.DataFrame) -> pd.DataFrame:
        return symbol_features(
            bars,
            self.feature_set,
            articles=self.articles.get(symbol),
            lookback_hours=self.lookback_hours,
            half_life_hours=self.half_life_hours,
        )

    def symbol(self, symbol: str, as_of: datetime | None = None) -> pd.DataFrame:
        bars = self.frames.get(symbol)
        if bars is None or len(bars) == 0:
            return pd.DataFrame(columns=["available_at", *self.names])
        if as_of is not None:
            known = pd.to_datetime(bars["available_at"], utc=True) <= pd.Timestamp(as_of)
            bars = bars.loc[known.to_numpy()]
        return self._features(symbol, bars)

    def latest(self, symbol: str, as_of: datetime) -> pd.Series | None:
        """The newest feature row known at ``as_of``, computed from the last
        ``LOOKBACK_BARS`` available bars only. None without enough history."""
        bars = self.frames.get(symbol)
        if bars is None or len(bars) == 0:
            return None
        known = pd.to_datetime(bars["available_at"], utc=True) <= pd.Timestamp(as_of)
        window = bars.loc[known.to_numpy()].iloc[-LOOKBACK_BARS:]
        if len(window) < LOOKBACK_BARS:
            return None
        row = self._features(symbol, window).iloc[-1]
        return None if row[list(self.names)].isna().any() else row
