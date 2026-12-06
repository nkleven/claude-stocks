"""Data quality: gap detection, staleness and latency classification."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from backend.core.calendar import TradingCalendar
from backend.core.config import DataQualityConfig
from backend.core.enums import DataFeedType, Timeframe
from backend.core.errors import StaleDataError
from backend.data.models import Quote

# Data fetched within this window of becoming available is labelled with the
# provider's latency class; older data is HISTORICAL.
LIVE_WINDOW = timedelta(minutes=15)


def classify_feed_type(
    available_at: datetime, now: datetime, provider_latency: str | None
) -> DataFeedType:
    if now - available_at >= LIVE_WINDOW:
        return DataFeedType.HISTORICAL
    if provider_latency == "realtime":
        return DataFeedType.REALTIME
    return DataFeedType.DELAYED


def missing_sessions(
    stored: Iterable[date],
    start: date,
    end: date,
    calendar: TradingCalendar,
    listed: date | None = None,
    delisted: date | None = None,
) -> list[date]:
    """Sessions in [start, end] (within the listing period) with no stored daily bar."""
    lo = max(start, listed) if listed else start
    hi = min(end, delisted) if delisted else end
    have = set(stored)
    return [d for d in calendar.sessions(lo, hi) if d not in have]


def missing_intraday(
    stored: Iterable[datetime],
    start: date,
    end: date,
    timeframe: Timeframe,
    calendar: TradingCalendar,
    extended_hours: bool = False,
) -> dict[date, int]:
    """Count of expected-but-missing intraday bars per session.

    Informational: thinly traded minutes legitimately produce no bar.
    """
    have = set(stored)
    out: dict[date, int] = {}
    for d in calendar.sessions(start, end):
        expected = calendar.expected_intraday_bars(d, timeframe, extended_hours)
        missing = sum(1 for ts in expected if ts not in have)
        if missing:
            out[d] = missing
    return out


@dataclass(frozen=True, slots=True)
class Freshness:
    is_stale: bool
    reason: str
    latest: datetime | None
    lag: float  # sessions for daily data, minutes for intraday


def bar_series_freshness(
    latest_bar_ts: datetime | None,
    timeframe: Timeframe,
    now: datetime,
    calendar: TradingCalendar,
    quality: DataQualityConfig,
) -> Freshness:
    if latest_bar_ts is None:
        return Freshness(True, "no bars stored", None, float("inf"))
    if timeframe is Timeframe.DAY_1:
        latest_date = calendar.local_date(latest_bar_ts)
        expected = calendar.last_completed_session(now)
        lag = calendar.sessions_between(latest_date, expected)
        stale = lag > quality.max_daily_bar_age_sessions
        reason = (
            f"latest daily bar {latest_date} is {lag} session(s) behind {expected}"
            if stale
            else "fresh"
        )
        return Freshness(stale, reason, latest_bar_ts, float(lag))

    available = calendar.bar_available_at(latest_bar_ts, timeframe)
    if calendar.is_open(now):
        reference = now
    else:
        last = calendar.last_completed_session(now)
        reference = min(now, calendar.session(last).close)
    lag_minutes = max(0.0, (reference - available).total_seconds() / 60)
    stale = lag_minutes > quality.max_intraday_bar_age_minutes
    reason = f"latest bar ends {lag_minutes:.0f} min before reference" if stale else "fresh"
    return Freshness(stale, reason, latest_bar_ts, lag_minutes)


def assert_quote_usable_for_trading(
    quote: Quote,
    now: datetime,
    quality: DataQualityConfig,
    allow_delayed: bool = False,
) -> None:
    """Raise StaleDataError unless the quote is recent and of an acceptable latency class.

    Used by the trading loop before any order decision (Phase 6); the risk engine
    performs the same check independently (Phase 4).
    """
    if quote.feed_type is DataFeedType.DELAYED and not allow_delayed:
        raise StaleDataError(f"{quote.symbol}: delayed quote not allowed for trading")
    if quote.feed_type is DataFeedType.HISTORICAL:
        raise StaleDataError(f"{quote.symbol}: historical quote cannot be used for trading")
    age = quote.age_seconds(now)
    if age > quality.max_quote_age_seconds:
        raise StaleDataError(
            f"{quote.symbol}: quote is {age:.0f}s old (max {quality.max_quote_age_seconds}s)"
        )
    if age < -5:
        raise StaleDataError(f"{quote.symbol}: quote timestamp is in the future")


def summarize_issue_codes(issues: Iterable[dict]) -> dict[str, int]:
    return dict(Counter(i["code"] for i in issues))
