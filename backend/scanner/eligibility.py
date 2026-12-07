"""Eligibility screen: a pure function of one symbol's stored daily bars and
listing facts. A symbol is eligible only if every hard check passes; facts that
are unknown (spread without a quote, market cap without a source, listing type
for CSV imports) follow the configured ``unknown_*`` policy and are flagged.

Hard exclusions:
* not a common stock / not on an allowed exchange / inactive or delisted (OTC
  venues are never in ``allowed_exchanges``);
* no bar for the last completed session (stale data, or halted / not trading);
* fewer than ``min_history_sessions`` bars, or more than
  ``max_missing_session_pct`` of calendar sessions missing in that window;
* last close below ``min_price`` (or above ``max_price``);
* average daily dollar volume below the minimum;
* annualized volatility outside the band;
* a close-to-close move above ``max_unexplained_gap_pct`` in the window (likely
  an unadjusted split or bad data; corporate-action-adjusted bars should not
  contain one);
* a scheduled earnings date within ``exclude_earnings_within_sessions``;
* a quoted spread wider than ``max_spread_pct`` (when a quote is available).
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date
from typing import Any

import numpy as np
import pandas as pd

from backend.core.config import ScannerConfig

TRADING_DAYS = 252


@dataclass(frozen=True)
class Listing:
    symbol: str
    name: str | None = None
    exchange: str | None = None
    instrument_type: str | None = None
    is_active: bool = True
    delisted: bool = False
    market_cap: float | None = None
    sector: str | None = None
    tradable: bool | None = None
    halted: bool | None = None


@dataclass
class Eligibility:
    symbol: str
    eligible: bool
    reasons: list[str] = field(default_factory=list)  # why excluded (codes)
    flags: list[str] = field(default_factory=list)  # unknowns allowed by policy
    metrics: dict[str, Any] = field(default_factory=dict)


def screen(
    listing: Listing,
    bars: pd.DataFrame,
    cfg: ScannerConfig,
    *,
    expected_sessions: list[date],
    last_session: date,
    sessions_to_earnings: int | None = None,
    spread_pct: float | None = None,
) -> Eligibility:
    """``expected_sessions``: the calendar sessions of the history window, ending
    at ``last_session`` (the last completed session)."""
    out = Eligibility(listing.symbol, True)
    reasons, flags, m = out.reasons, out.flags, out.metrics

    def policy(unknown_policy: str, code: str) -> None:
        if unknown_policy == "exclude":
            reasons.append(code)
        else:
            flags.append(code)

    # -- listing ---------------------------------------------------------------------
    if listing.delisted or not listing.is_active:
        reasons.append("inactive_or_delisted")
    if listing.halted is True:
        reasons.append("halted")
    if listing.tradable is False:
        reasons.append("not_tradable")
    elif listing.tradable is None:
        policy(cfg.unknown_tradability, "tradability_unknown")
    if listing.halted is None:
        flags.append("halt_status_unknown")
    if listing.instrument_type is None or listing.exchange is None:
        policy(cfg.unknown_listing, "listing_unknown")
    else:
        if listing.instrument_type.upper() not in {t.upper() for t in cfg.allowed_instrument_types}:
            reasons.append("not_common_stock")
        if listing.exchange.upper() not in {x.upper() for x in cfg.allowed_exchanges}:
            reasons.append("exchange_not_allowed")

    # -- data ------------------------------------------------------------------------
    if len(bars) == 0:
        reasons.append("no_data")
        out.eligible = False
        return out
    columns = ["open", "high", "low", "close", "volume"]
    if (
        not set(columns) <= set(bars.columns)
        or not isinstance(bars.index, pd.DatetimeIndex)
        or bars.index.tz is None
        or not bars.index.is_monotonic_increasing
        or bars.index.has_duplicates
    ):
        reasons.append("invalid_data")
        out.eligible = False
        return out
    values = bars[columns].to_numpy(dtype=float)
    if (
        not np.isfinite(values).all()
        or (values[:, :4] <= 0).any()
        or (values[:, 4] < 0).any()
        or (bars["high"] < bars[["open", "close", "low"]].max(axis=1)).any()
        or (bars["low"] > bars[["open", "close", "high"]].min(axis=1)).any()
    ):
        reasons.append("invalid_data")
        out.eligible = False
        return out
    days = [pd.Timestamp(ts).tz_convert("America/New_York").date() for ts in bars.index]
    last_bar = days[-1]
    m["last_bar_session"] = last_bar.isoformat()
    if last_bar != last_session:
        reasons.append("stale_or_halted")
    window = expected_sessions[-cfg.min_history_sessions :]
    have = set(days)
    if len(bars) < cfg.min_history_sessions:
        reasons.append("insufficient_history")
    missing = sum(1 for d in window if d not in have)
    m["missing_sessions"] = missing
    if window and missing / len(window) > cfg.max_missing_session_pct:
        reasons.append("incomplete_data")

    close = bars["close"].astype(float).to_numpy()
    volume = bars["volume"].astype(float).to_numpy()
    if volume[-1] == 0:
        reasons.append("no_trading_volume")
    price = float(close[-1])
    m["price"] = price
    if not math.isfinite(price) or price < cfg.min_price:
        reasons.append("price_below_minimum")
    if cfg.max_price is not None and price > cfg.max_price:
        reasons.append("price_above_maximum")

    n = cfg.liquidity_lookback_sessions
    if len(close) >= n:
        adv_dollar = float(np.mean(close[-n:] * volume[-n:]))
        m["avg_dollar_volume"] = adv_dollar
        m["avg_volume"] = float(np.mean(volume[-n:]))
        if adv_dollar < cfg.min_avg_dollar_volume:
            reasons.append("illiquid")
    else:
        reasons.append("illiquid")

    rets = np.diff(np.log(close[-(cfg.min_history_sessions + 1) :]))
    rets = rets[np.isfinite(rets)]
    if len(rets) >= 20:
        vol = float(np.std(rets[-63:], ddof=1) * math.sqrt(TRADING_DAYS))
        m["annual_volatility"] = vol
        if vol < cfg.min_annual_volatility:
            reasons.append("volatility_too_low")
        if vol > cfg.max_annual_volatility:
            reasons.append("volatility_too_high")
        biggest = float(np.max(np.abs(np.expm1(rets))))
        m["largest_move"] = biggest
        if biggest > cfg.max_unexplained_gap_pct:
            reasons.append("unexplained_gap")

    # -- market cap, spread, earnings ---------------------------------------------------
    if cfg.min_market_cap is not None:
        if listing.market_cap is None:
            policy(cfg.unknown_market_cap, "market_cap_unknown")
        elif listing.market_cap < cfg.min_market_cap:
            reasons.append("market_cap_below_minimum")
    m["market_cap"] = listing.market_cap
    if spread_pct is None:
        policy(cfg.unknown_spread, "spread_unknown")
    else:
        m["spread_pct"] = spread_pct
        if not math.isfinite(spread_pct) or spread_pct < 0 or spread_pct > cfg.max_spread_pct:
            reasons.append("spread_too_wide")
    m["sessions_to_earnings"] = sessions_to_earnings
    if (
        sessions_to_earnings is not None
        and 0 <= sessions_to_earnings <= cfg.exclude_earnings_within_sessions
    ):
        reasons.append("earnings_soon")

    out.eligible = not reasons
    return out
