import dataclasses
from datetime import UTC, date, datetime, timedelta

import pytest

from backend.core.config import DataQualityConfig
from backend.core.enums import Adjustment, DataFeedType, IssueSeverity, Timeframe
from backend.core.errors import StaleDataError
from backend.data.models import Bar, Quote
from backend.data.quality import (
    assert_quote_usable_for_trading,
    bar_series_freshness,
    classify_feed_type,
    missing_intraday,
    missing_sessions,
)
from backend.data.validation import validate_bars, validate_quote
from tests.fixtures import synthetic_daily_bars

Q = DataQualityConfig()
NOW = datetime(2024, 7, 10, 22, 0, tzinfo=UTC)


def daily(calendar, d: date, **kw) -> Bar:
    base = dict(
        symbol="AAPL",
        timeframe=Timeframe.DAY_1,
        ts=calendar.daily_bar_timestamp(d),
        open=100.0,
        high=101.0,
        low=99.0,
        close=100.5,
        volume=1e6,
        provider="t",
        adjustment=Adjustment.ALL,
    )
    base.update(kw)
    return Bar(**base)


def codes(result):
    return [issue.code for _, issue in result.rejected]


def test_valid_bars_pass_and_are_sorted(calendar):
    bars = synthetic_daily_bars("AAPL", date(2024, 7, 1), date(2024, 7, 10), calendar)
    result = validate_bars(list(reversed(bars)), now=NOW, calendar=calendar, quality=Q)
    assert result.valid == bars
    assert not result.rejected and not result.warnings


@pytest.mark.parametrize(
    ("kw", "code"),
    [
        ({"high": 98.0}, "high_below_low"),
        ({"high": 100.2}, "high_below_open_close"),
        ({"low": 100.6, "high": 101.0}, "low_above_open_close"),
        ({"open": 0.0}, "non_positive_price"),
        ({"close": float("nan")}, "non_finite_price"),
        ({"high": float("inf")}, "non_finite_price"),
        ({"volume": -5.0}, "invalid_volume"),
    ],
)
def test_bad_ohlc_rejected(calendar, kw, code):
    result = validate_bars(
        [daily(calendar, date(2024, 7, 9), **kw)], now=NOW, calendar=calendar, quality=Q
    )
    assert codes(result) == [code]
    assert not result.valid


def test_non_session_and_misaligned_daily(calendar):
    holiday = daily(calendar, date(2024, 7, 4))
    weekend = daily(calendar, date(2024, 7, 6))
    misaligned = dataclasses.replace(
        daily(calendar, date(2024, 7, 9)), ts=datetime(2024, 7, 9, tzinfo=UTC)
    )
    result = validate_bars([holiday, weekend, misaligned], now=NOW, calendar=calendar, quality=Q)
    assert sorted(codes(result)) == ["misaligned_timestamp", "non_session_date", "non_session_date"]
    assert "Independence Day" in result.rejected[0][1].message


def test_future_and_incomplete_bars(calendar):
    future = daily(calendar, date(2024, 7, 12))
    # 2024-07-10 daily bar while the session is still open: skipped, never stored.
    during_session = datetime(2024, 7, 10, 15, 0, tzinfo=UTC)
    today = daily(calendar, date(2024, 7, 10))
    result = validate_bars([future], now=NOW, calendar=calendar, quality=Q)
    assert codes(result) == ["future_timestamp"]
    result = validate_bars([today], now=during_session, calendar=calendar, quality=Q)
    assert result.skipped_incomplete == [today] and not result.valid and not result.rejected
    result = validate_bars([today], now=NOW, calendar=calendar, quality=Q)
    assert result.valid == [today]


def test_duplicates_rejected(calendar):
    a = daily(calendar, date(2024, 7, 9))
    b = dataclasses.replace(a, close=100.9)
    result = validate_bars([a, b], now=NOW, calendar=calendar, quality=Q)
    assert len(result.valid) == 1
    assert codes(result) == ["duplicate"]
    assert "conflicting" in result.rejected[0][1].message


def test_warnings_keep_rows(calendar):
    a = daily(calendar, date(2024, 7, 8))
    jump = daily(calendar, date(2024, 7, 9), open=140, high=141, low=139, close=140, vwap=150.0)
    zero = daily(calendar, date(2024, 7, 10), open=140, high=141, low=139, close=140, volume=0.0)
    result = validate_bars([a, jump, zero], now=NOW, calendar=calendar, quality=Q)
    assert len(result.valid) == 3
    assert sorted(w.code for w in result.warnings) == [
        "large_move",
        "vwap_outside_range",
        "zero_volume",
    ]
    assert all(w.severity is IssueSeverity.WARNING for w in result.warnings)


def intraday(ts, **kw):
    base = dict(
        symbol="AAPL",
        timeframe=Timeframe.MIN_5,
        ts=ts,
        open=100.0,
        high=101.0,
        low=99.0,
        close=100.5,
        volume=1000.0,
        provider="t",
    )
    base.update(kw)
    return Bar(**base)


def test_intraday_session_and_alignment(calendar):
    ok = intraday(datetime(2024, 7, 9, 13, 30, tzinfo=UTC))  # 09:30 ET
    pre = intraday(datetime(2024, 7, 9, 12, 0, tzinfo=UTC))  # 08:00 ET
    misaligned = intraday(datetime(2024, 7, 9, 13, 32, tzinfo=UTC))
    after_early_close = intraday(datetime(2024, 7, 3, 17, 30, tzinfo=UTC))
    result = validate_bars(
        [ok, pre, misaligned, after_early_close], now=NOW, calendar=calendar, quality=Q
    )
    assert result.valid == [ok]
    assert sorted(codes(result)) == ["misaligned_timestamp", "outside_session", "outside_session"]
    extended = DataQualityConfig(allow_extended_hours=True)
    result = validate_bars([pre], now=NOW, calendar=calendar, quality=extended)
    assert result.valid == [pre]


def quote(**kw):
    base = dict(
        symbol="AAPL",
        ts=NOW - timedelta(seconds=2),
        provider="t",
        feed_type=DataFeedType.REALTIME,
        received_at=NOW,
        bid=100.0,
        ask=100.05,
    )
    base.update(kw)
    return Quote(**base)


def test_quote_validation():
    assert validate_quote(quote(), now=NOW, quality=Q) == []
    assert [i.code for i in validate_quote(quote(bid=101.0), now=NOW, quality=Q)] == [
        "crossed_quote"
    ]
    assert [i.code for i in validate_quote(quote(bid=None, ask=None), now=NOW, quality=Q)] == [
        "empty_quote"
    ]
    assert [i.code for i in validate_quote(quote(bid=90.0), now=NOW, quality=Q)] == ["wide_spread"]
    assert [
        i.code for i in validate_quote(quote(ts=NOW - timedelta(minutes=5)), now=NOW, quality=Q)
    ] == ["stale_quote"]
    assert [
        i.code for i in validate_quote(quote(ts=NOW + timedelta(minutes=1)), now=NOW, quality=Q)
    ] == ["future_timestamp"]
    last_only = quote(bid=None, ask=None, last=100.0)
    assert validate_quote(last_only, now=NOW, quality=Q) == []
    assert last_only.reference_price == 100.0
    assert quote().mid == pytest.approx(100.025)


def test_quote_trading_gate():
    assert_quote_usable_for_trading(quote(), NOW, Q)
    with pytest.raises(StaleDataError, match="delayed"):
        assert_quote_usable_for_trading(quote(feed_type=DataFeedType.DELAYED), NOW, Q)
    assert_quote_usable_for_trading(
        quote(feed_type=DataFeedType.DELAYED), NOW, Q, allow_delayed=True
    )
    with pytest.raises(StaleDataError, match="old"):
        assert_quote_usable_for_trading(quote(ts=NOW - timedelta(minutes=2)), NOW, Q)
    with pytest.raises(StaleDataError, match="historical"):
        assert_quote_usable_for_trading(quote(feed_type=DataFeedType.HISTORICAL), NOW, Q)


def test_classify_feed_type():
    avail = NOW - timedelta(minutes=1)
    assert classify_feed_type(avail, NOW, "realtime") is DataFeedType.REALTIME
    assert classify_feed_type(avail, NOW, "delayed") is DataFeedType.DELAYED
    assert classify_feed_type(NOW - timedelta(hours=1), NOW, "realtime") is DataFeedType.HISTORICAL


def test_missing_sessions(calendar):
    stored = [date(2024, 7, 1), date(2024, 7, 2), date(2024, 7, 5)]
    assert missing_sessions(stored, date(2024, 7, 1), date(2024, 7, 8), calendar) == [
        date(2024, 7, 3),
        date(2024, 7, 8),
    ]
    # Respect listing dates.
    assert missing_sessions(
        [], date(2024, 7, 1), date(2024, 7, 8), calendar, listed=date(2024, 7, 8)
    ) == [date(2024, 7, 8)]


def test_missing_intraday(calendar):
    expected = calendar.expected_intraday_bars(date(2024, 7, 9), Timeframe.MIN_15)
    out = missing_intraday(
        expected[:-2], date(2024, 7, 9), date(2024, 7, 9), Timeframe.MIN_15, calendar
    )
    assert out == {date(2024, 7, 9): 2}


def test_daily_freshness(calendar):
    # Tuesday 10:00 ET: last completed session is Monday 07-08.
    now = datetime(2024, 7, 9, 14, 0, tzinfo=UTC)
    fresh = bar_series_freshness(
        calendar.daily_bar_timestamp(date(2024, 7, 8)), Timeframe.DAY_1, now, calendar, Q
    )
    assert not fresh.is_stale
    stale = bar_series_freshness(
        calendar.daily_bar_timestamp(date(2024, 7, 5)), Timeframe.DAY_1, now, calendar, Q
    )
    assert stale.is_stale and stale.lag == 1
    assert bar_series_freshness(None, Timeframe.DAY_1, now, calendar, Q).is_stale


def test_intraday_freshness(calendar):
    now = datetime(2024, 7, 9, 15, 0, tzinfo=UTC)  # market open
    recent = bar_series_freshness(
        datetime(2024, 7, 9, 14, 50, tzinfo=UTC), Timeframe.MIN_5, now, calendar, Q
    )
    assert not recent.is_stale
    old = bar_series_freshness(
        datetime(2024, 7, 9, 14, 0, tzinfo=UTC), Timeframe.MIN_5, now, calendar, Q
    )
    assert old.is_stale
    # After the close, a bar ending at the close is fresh.
    evening = datetime(2024, 7, 9, 23, 0, tzinfo=UTC)
    last = bar_series_freshness(
        datetime(2024, 7, 9, 19, 55, tzinfo=UTC), Timeframe.MIN_5, evening, calendar, Q
    )
    assert not last.is_stale
