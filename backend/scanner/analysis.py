"""Causal scanner snapshots and scanner-only strategy quality requirements."""

from __future__ import annotations

import math
from typing import Any

import pandas as pd

from backend.strategies import indicators as ind

REQUIRED = (
    "sma_20",
    "sma_50",
    "sma_100",
    "sma_200",
    "ema_9",
    "ema_21",
    "rsi_14",
    "adx_14",
    "atr_14",
    "macd",
    "macd_signal",
    "macd_histogram",
    "relative_strength_63",
    "relative_volume_20",
    "momentum_5",
    "momentum_20",
)


def snapshot(bars: pd.DataFrame, benchmark: pd.Series) -> dict[str, Any]:
    out = ind.indicator_snapshot(bars, benchmark)
    c, v = bars["close"], bars["volume"]
    price = float(c.iloc[-1])
    out.update(
        sma_100=float(ind.sma(c, 100).iloc[-1]),
        ema_9=float(ind.ema(c, 9).iloc[-1]),
        ema_21=float(ind.ema(c, 21).iloc[-1]),
        avg_volume_20=float(v.iloc[-20:].mean()),
        avg_volume_50=float(v.iloc[-50:].mean()),
        atr_pct=out["atr_14"] / price if out["atr_14"] is not None else None,
        recent_high=float(bars["high"].iloc[-20:].max()),
        recent_low=float(bars["low"].iloc[-20:].min()),
        gap_pct=float(bars["open"].iloc[-1] / c.iloc[-2] - 1),
        unusual_volume=bool(out["relative_volume_20"] and out["relative_volume_20"] >= 2),
    )
    for n in (5, 10, 20, 60):
        out[f"momentum_{n}"] = float(ind.rate_of_change(c, n).iloc[-1])
    for n in (20, 50, 100, 200):
        value = out[f"sma_{n}"]
        out[f"distance_sma_{n}"] = price / value - 1 if value else None
    out["pullback_level"] = out["ema_21"]
    out["breakout_level"] = out["donchian_upper_20"]
    if any(out[k] is None or not math.isfinite(out[k]) for k in REQUIRED):
        raise ValueError("missing or non-finite required technical indicators")
    return out


def quality_checks(strategy: str, m: dict[str, Any]) -> list[dict[str, Any]]:
    common = [
        ("positive_20_session_momentum", m["momentum_20"] > 0),
        ("above_sma_200", m["close"] > m["sma_200"]),
    ]
    checks = {
        "momentum": [
            ("positive_relative_strength", m["relative_strength_63"] > 0),
            ("increasing_volume", m["relative_volume_20"] >= 1),
            ("bullish_alignment", m["close"] > m["sma_20"] > m["sma_50"] > m["sma_200"]),
            ("positive_short_momentum", m["momentum_5"] > 0),
        ],
        "breakout": [
            ("confirmed_close_above_prior_high", m["close"] > m["breakout_level"]),
            ("volume_confirmation", m["relative_volume_20"] >= 1.5),
        ],
        "trend_following": [
            ("strong_adx", m["adx_14"] >= 25),
            ("positive_directional_movement", m["plus_di_14"] > m["minus_di_14"]),
            ("healthy_extension", 0 < m["distance_sma_50"] <= 0.15),
        ],
        "pullback": [
            ("bullish_long_term_alignment", m["sma_50"] > m["sma_200"]),
            ("controlled_pullback", m["close"] >= m["ema_21"] * 0.97),
            ("stabilized_momentum", m["momentum_5"] > -0.05 and 35 <= m["rsi_14"] <= 65),
        ],
    }
    return [{"name": name, "passed": bool(passed)} for name, passed in common + checks[strategy]]


def chart(bars: pd.DataFrame) -> list[dict[str, Any]]:
    series = {f"sma_{n}": ind.sma(bars["close"], n) for n in (20, 50, 200)}
    return [
        {
            "date": ts.date().isoformat(),
            "close": float(row["close"]),
            "volume": float(row["volume"]),
            **{k: float(v.loc[ts]) if pd.notna(v.loc[ts]) else None for k, v in series.items()},
        }
        for ts, row in bars.iloc[-100:].iterrows()
    ]
