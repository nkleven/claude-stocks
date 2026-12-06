"""NYSE calendar tests against the exchange's published holiday/early-close schedules."""

from datetime import UTC, date, datetime, time

import pytest

from backend.core.calendar import TradingCalendar, easter_sunday, nyse_early_closes, nyse_holidays
from backend.core.enums import Timeframe

cal = TradingCalendar()

PUBLISHED_HOLIDAYS = {
    2024: [
        date(2024, 1, 1),
        date(2024, 1, 15),
        date(2024, 2, 19),
        date(2024, 3, 29),
        date(2024, 5, 27),
        date(2024, 6, 19),
        date(2024, 7, 4),
        date(2024, 9, 2),
        date(2024, 11, 28),
        date(2024, 12, 25),
    ],
    2025: [
        date(2025, 1, 1),
        date(2025, 1, 9),
        date(2025, 1, 20),
        date(2025, 2, 17),
        date(2025, 4, 18),
        date(2025, 5, 26),
        date(2025, 6, 19),
        date(2025, 7, 4),
        date(2025, 9, 1),
        date(2025, 11, 27),
        date(2025, 12, 25),
    ],
    2026: [
        date(2026, 1, 1),
        date(2026, 1, 19),
        date(2026, 2, 16),
        date(2026, 4, 3),
        date(2026, 5, 25),
        date(2026, 6, 19),
        date(2026, 7, 3),
        date(2026, 9, 7),
        date(2026, 11, 26),
        date(2026, 12, 25),
    ],
}

PUBLISHED_EARLY_CLOSES = {
    2024: [date(2024, 7, 3), date(2024, 11, 29), date(2024, 12, 24)],
    2025: [date(2025, 7, 3), date(2025, 11, 28), date(2025, 12, 24)],
    2026: [date(2026, 11, 27), date(2026, 12, 24)],
}


@pytest.mark.parametrize("year", sorted(PUBLISHED_HOLIDAYS))
def test_holidays_match_published_schedule(year):
    assert sorted(nyse_holidays(year)) == PUBLISHED_HOLIDAYS[year]


@pytest.mark.parametrize("year", sorted(PUBLISHED_EARLY_CLOSES))
def test_early_closes_match_published_schedule(year):
    assert sorted(nyse_early_closes(year)) == PUBLISHED_EARLY_CLOSES[year]


@pytest.mark.parametrize(
    ("year", "expected"),
    [
        (2000, date(2000, 4, 23)),
        (2019, date(2019, 4, 21)),
        (2024, date(2024, 3, 31)),
        (2025, date(2025, 4, 20)),
        (2026, date(2026, 4, 5)),
    ],
)
def test_easter(year, expected):
    assert easter_sunday(year) == expected


def test_observance_rules():
    # New Year's Day on Saturday is NOT observed on the preceding Friday.
    assert cal.is_session(date(2021, 12, 31))
    assert date(2022, 1, 1) not in nyse_holidays(2022)
    # New Year's Day on Sunday is observed Monday.
    assert cal.holiday_name(date(2023, 1, 2)) == "New Year's Day"
    # Christmas on Saturday observed Friday.
    assert cal.holiday_name(date(2021, 12, 24)) == "Christmas Day"
    # Juneteenth on Sunday observed Monday (first year 2022); not a holiday before 2022.
    assert cal.holiday_name(date(2022, 6, 20)) is not None
    assert cal.is_session(date(2021, 6, 18))
    # Independence Day on Sunday observed Monday; no early close the Friday before.
    assert cal.holiday_name(date(2021, 7, 5)) == "Independence Day"
    assert not cal.is_early_close(date(2021, 7, 2))
    # Special closures.
    assert cal.holiday_name(date(2012, 10, 29)) == "Hurricane Sandy"
    assert not cal.is_session(date(2001, 9, 11))


def test_weekends_are_not_sessions():
    assert not cal.is_session(date(2024, 7, 6))
    assert not cal.is_session(date(2024, 7, 7))


def test_session_times_and_dst():
    # EST (UTC-5)
    s = cal.session(date(2024, 3, 8))
    assert s.open == datetime(2024, 3, 8, 14, 30, tzinfo=UTC)
    assert s.close == datetime(2024, 3, 8, 21, 0, tzinfo=UTC)
    # EDT (UTC-4) after the March 10 2024 DST change
    s = cal.session(date(2024, 3, 11))
    assert s.open == datetime(2024, 3, 11, 13, 30, tzinfo=UTC)
    # Early close at 13:00 ET
    s = cal.session(date(2024, 7, 3))
    assert s.early_close
    assert s.close == datetime(2024, 7, 3, 17, 0, tzinfo=UTC)
    assert s.after_hours_close == datetime(2024, 7, 3, 21, 0, tzinfo=UTC)


def test_session_on_holiday_raises():
    with pytest.raises(ValueError):
        cal.session(date(2024, 12, 25))


def test_sessions_and_navigation():
    assert cal.sessions(date(2024, 12, 23), date(2024, 12, 27)) == [
        date(2024, 12, 23),
        date(2024, 12, 24),
        date(2024, 12, 26),
        date(2024, 12, 27),
    ]
    assert cal.next_session(date(2024, 7, 3)) == date(2024, 7, 5)
    assert cal.previous_session(date(2024, 7, 8)) == date(2024, 7, 5)
    assert cal.next_session(date(2024, 7, 5), inclusive=True) == date(2024, 7, 5)
    assert cal.sessions_between(date(2024, 7, 3), date(2024, 7, 8)) == 2
    # 2024 had 252 trading sessions.
    assert len(cal.sessions(date(2024, 1, 1), date(2024, 12, 31))) == 252


def test_is_open_and_clock():
    assert cal.is_open(datetime(2024, 7, 2, 14, 0, tzinfo=UTC))  # 10:00 ET
    assert not cal.is_open(datetime(2024, 7, 3, 17, 30, tzinfo=UTC))  # after early close
    assert not cal.is_open(datetime(2024, 7, 2, 12, 0, tzinfo=UTC))  # 08:00 ET
    assert cal.is_open(datetime(2024, 7, 2, 12, 0, tzinfo=UTC), extended_hours=True)

    weekend = cal.clock(datetime(2024, 7, 6, 15, 0, tzinfo=UTC))
    assert not weekend.is_open
    assert weekend.next_open == datetime(2024, 7, 8, 13, 30, tzinfo=UTC)
    assert weekend.next_close == datetime(2024, 7, 8, 20, 0, tzinfo=UTC)

    pre_open = cal.clock(datetime(2024, 7, 8, 12, 0, tzinfo=UTC))
    assert pre_open.next_open == datetime(2024, 7, 8, 13, 30, tzinfo=UTC)

    mid = cal.clock(datetime(2024, 7, 8, 15, 0, tzinfo=UTC))
    assert mid.is_open and mid.session_date == date(2024, 7, 8)
    assert mid.next_close == datetime(2024, 7, 8, 20, 0, tzinfo=UTC)


def test_naive_datetimes_rejected():
    with pytest.raises(ValueError):
        cal.is_open(datetime(2024, 7, 2, 14, 0))


def test_last_completed_session():
    assert cal.last_completed_session(datetime(2024, 7, 8, 15, 0, tzinfo=UTC)) == date(2024, 7, 5)
    assert cal.last_completed_session(datetime(2024, 7, 8, 20, 0, tzinfo=UTC)) == date(2024, 7, 8)
    assert cal.last_completed_session(datetime(2024, 7, 6, 12, 0, tzinfo=UTC)) == date(2024, 7, 5)


def test_bar_conventions():
    ts = cal.daily_bar_timestamp(date(2024, 1, 2))
    assert ts == datetime(2024, 1, 2, 5, 0, tzinfo=UTC)  # midnight EST
    assert cal.local_date(ts) == date(2024, 1, 2)
    # Daily bar only available at the close (no look-ahead within the day).
    assert cal.bar_available_at(ts, Timeframe.DAY_1) == datetime(2024, 1, 2, 21, 0, tzinfo=UTC)
    early = cal.daily_bar_timestamp(date(2024, 7, 3))
    assert cal.bar_available_at(early, Timeframe.DAY_1).astimezone(cal.timezone).time() == time(13)
    minute = datetime(2024, 1, 2, 14, 30, tzinfo=UTC)
    assert cal.bar_available_at(minute, Timeframe.MIN_5) == datetime(2024, 1, 2, 14, 35, tzinfo=UTC)


def test_expected_intraday_bars():
    bars = cal.expected_intraday_bars(date(2024, 1, 2), Timeframe.MIN_1)
    assert len(bars) == 390
    assert bars[0] == datetime(2024, 1, 2, 14, 30, tzinfo=UTC)
    assert len(cal.expected_intraday_bars(date(2024, 7, 3), Timeframe.MIN_5)) == 42  # 3.5h
    hourly = cal.expected_intraday_bars(date(2024, 1, 2), Timeframe.HOUR_1)
    assert hourly[0] == datetime(2024, 1, 2, 14, 0, tzinfo=UTC)  # 09:00 ET clock-aligned
    with pytest.raises(ValueError):
        cal.expected_intraday_bars(date(2024, 1, 2), Timeframe.DAY_1)


def test_unsupported_year():
    with pytest.raises(ValueError):
        nyse_holidays(1999)
