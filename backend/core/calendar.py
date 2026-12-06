"""NYSE trading calendar.

Rule-based holidays with NYSE observance rules, early closes (13:00 ET) and documented
special closures. Valid for 2000 onward. Unscheduled closures (national mourning,
disasters) must be added to ``SPECIAL_CLOSURES`` when announced; Phase 6 also
cross-checks the broker's market clock before trading.

Conventions
-----------
* Regular session 09:30-16:00 America/New_York; early close 13:00.
* Pre-market 04:00-09:30; after-hours 16:00-20:00 (17:00 on early-close days).
* Daily bars are timestamped at 00:00 America/New_York of the session date,
  expressed in UTC (matching Alpaca and Polygon), and become *available* at the
  session close.
* Intraday bars are timestamped at the bar start and become available at bar end.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from functools import lru_cache
from zoneinfo import ZoneInfo

from backend.core.clock import ensure_utc
from backend.core.enums import Timeframe

NY = ZoneInfo("America/New_York")
REGULAR_OPEN = time(9, 30)
REGULAR_CLOSE = time(16, 0)
EARLY_CLOSE = time(13, 0)
PRE_MARKET_OPEN = time(4, 0)
AFTER_HOURS_CLOSE = time(20, 0)
EARLY_AFTER_HOURS_CLOSE = time(17, 0)
MIN_SUPPORTED_YEAR = 2000

# Full-day closures not produced by the holiday rules.
SPECIAL_CLOSURES: dict[date, str] = {
    date(2001, 9, 11): "September 11 attacks",
    date(2001, 9, 12): "September 11 attacks",
    date(2001, 9, 13): "September 11 attacks",
    date(2001, 9, 14): "September 11 attacks",
    date(2004, 6, 11): "National Day of Mourning (President Reagan)",
    date(2007, 1, 2): "National Day of Mourning (President Ford)",
    date(2012, 10, 29): "Hurricane Sandy",
    date(2012, 10, 30): "Hurricane Sandy",
    date(2018, 12, 5): "National Day of Mourning (President G.H.W. Bush)",
    date(2025, 1, 9): "National Day of Mourning (President Carter)",
}

# Early closes not produced by the rules (none known since 2000 beyond the rules).
SPECIAL_EARLY_CLOSES: dict[date, time] = {}


@dataclass(frozen=True, slots=True)
class Session:
    date: date
    open: datetime  # UTC
    close: datetime  # UTC
    early_close: bool
    pre_market_open: datetime  # UTC
    after_hours_close: datetime  # UTC


@dataclass(frozen=True, slots=True)
class MarketClock:
    timestamp: datetime
    is_open: bool
    session_date: date | None  # session in progress, if any
    next_open: datetime
    next_close: datetime


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    first = date(year, month, 1)
    offset = (weekday - first.weekday()) % 7
    return first + timedelta(days=offset + 7 * (n - 1))


def _last_weekday(year: int, month: int, weekday: int) -> date:
    nxt = date(year + (month == 12), month % 12 + 1, 1)
    last = nxt - timedelta(days=1)
    return last - timedelta(days=(last.weekday() - weekday) % 7)


def easter_sunday(year: int) -> date:
    """Gregorian Easter (Anonymous Gregorian algorithm)."""
    a = year % 19
    b, c = divmod(year, 100)
    d, e = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    l_ = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l_) // 451
    month, day = divmod(h + l_ - 7 * m + 114, 31)
    return date(year, month, day + 1)


def _observed(d: date) -> date:
    """Saturday holidays are observed Friday, Sunday holidays Monday."""
    if d.weekday() == 5:
        return d - timedelta(days=1)
    if d.weekday() == 6:
        return d + timedelta(days=1)
    return d


@lru_cache(maxsize=256)
def nyse_holidays(year: int) -> dict[date, str]:
    if year < MIN_SUPPORTED_YEAR:
        raise ValueError(f"calendar supports {MIN_SUPPORTED_YEAR} onward, got {year}")
    MON, THU = 0, 3
    h: dict[date, str] = {}

    # New Year's Day: Sunday -> Monday. Saturday -> NOT observed on the prior Friday.
    ny = date(year, 1, 1)
    if ny.weekday() == 6:
        h[ny + timedelta(days=1)] = "New Year's Day"
    elif ny.weekday() != 5:
        h[ny] = "New Year's Day"

    h[_nth_weekday(year, 1, MON, 3)] = "Martin Luther King Jr. Day"
    h[_nth_weekday(year, 2, MON, 3)] = "Washington's Birthday"
    h[easter_sunday(year) - timedelta(days=2)] = "Good Friday"
    h[_last_weekday(year, 5, MON)] = "Memorial Day"
    if year >= 2022:
        h[_observed(date(year, 6, 19))] = "Juneteenth National Independence Day"
    h[_observed(date(year, 7, 4))] = "Independence Day"
    h[_nth_weekday(year, 9, MON, 1)] = "Labor Day"
    h[_nth_weekday(year, 11, THU, 4)] = "Thanksgiving Day"
    h[_observed(date(year, 12, 25))] = "Christmas Day"

    for d, name in SPECIAL_CLOSURES.items():
        if d.year == year:
            h[d] = name
    return h


@lru_cache(maxsize=256)
def nyse_early_closes(year: int) -> dict[date, time]:
    closes: dict[date, time] = {}
    july3 = date(year, 7, 3)
    if july3.weekday() <= 3:  # Mon-Thu, with July 4 a weekday holiday the next day
        closes[july3] = EARLY_CLOSE
    thanksgiving = _nth_weekday(year, 11, 3, 4)
    closes[thanksgiving + timedelta(days=1)] = EARLY_CLOSE
    xmas_eve = date(year, 12, 24)
    if xmas_eve.weekday() <= 3:
        closes[xmas_eve] = EARLY_CLOSE
    for d, t in SPECIAL_EARLY_CLOSES.items():
        if d.year == year:
            closes[d] = t
    holidays = nyse_holidays(year)
    return {d: t for d, t in closes.items() if d not in holidays}


def _utc(d: date, t: time) -> datetime:
    return datetime.combine(d, t, tzinfo=NY).astimezone(UTC)


class TradingCalendar:
    """NYSE calendar. Stateless and cheap to construct."""

    exchange = "XNYS"
    timezone = NY

    def holiday_name(self, d: date) -> str | None:
        return nyse_holidays(d.year).get(d)

    def is_session(self, d: date) -> bool:
        return d.weekday() < 5 and d not in nyse_holidays(d.year)

    def close_time(self, d: date) -> time:
        return nyse_early_closes(d.year).get(d, REGULAR_CLOSE)

    def is_early_close(self, d: date) -> bool:
        return d in nyse_early_closes(d.year)

    def session(self, d: date) -> Session:
        if not self.is_session(d):
            raise ValueError(f"{d} is not a trading session")
        early = self.is_early_close(d)
        return Session(
            date=d,
            open=_utc(d, REGULAR_OPEN),
            close=_utc(d, self.close_time(d)),
            early_close=early,
            pre_market_open=_utc(d, PRE_MARKET_OPEN),
            after_hours_close=_utc(d, EARLY_AFTER_HOURS_CLOSE if early else AFTER_HOURS_CLOSE),
        )

    def sessions(self, start: date, end: date) -> list[date]:
        """All session dates in [start, end]."""
        out: list[date] = []
        d = start
        while d <= end:
            if self.is_session(d):
                out.append(d)
            d += timedelta(days=1)
        return out

    def next_session(self, d: date, inclusive: bool = False) -> date:
        cur = d if inclusive else d + timedelta(days=1)
        while not self.is_session(cur):
            cur += timedelta(days=1)
        return cur

    def previous_session(self, d: date, inclusive: bool = False) -> date:
        cur = d if inclusive else d - timedelta(days=1)
        while not self.is_session(cur):
            cur -= timedelta(days=1)
        return cur

    def sessions_between(self, earlier: date, later: date) -> int:
        """Number of sessions strictly after ``earlier`` up to and including ``later``."""
        if later <= earlier:
            return 0
        return len(self.sessions(earlier + timedelta(days=1), later))

    # -- timestamps ------------------------------------------------------------------

    def local_date(self, ts: datetime) -> date:
        return ensure_utc(ts).astimezone(NY).date()

    def is_open(self, ts: datetime, extended_hours: bool = False) -> bool:
        ts = ensure_utc(ts)
        d = self.local_date(ts)
        if not self.is_session(d):
            return False
        s = self.session(d)
        if extended_hours:
            return s.pre_market_open <= ts < s.after_hours_close
        return s.open <= ts < s.close

    def clock(self, ts: datetime) -> MarketClock:
        ts = ensure_utc(ts)
        d = self.local_date(ts)
        is_open = self.is_open(ts)
        if is_open:
            current = self.session(d)
            next_close = current.close
            next_open = self.session(self.next_session(d)).open
            session_date: date | None = d
        else:
            session_date = None
            if self.is_session(d) and ts < self.session(d).open:
                nxt = self.session(d)
            else:
                nxt = self.session(self.next_session(d))
            next_open, next_close = nxt.open, nxt.close
        return MarketClock(
            timestamp=ts,
            is_open=is_open,
            session_date=session_date,
            next_open=next_open,
            next_close=next_close,
        )

    def last_completed_session(self, ts: datetime) -> date:
        """Most recent session whose regular close is at or before ``ts``."""
        ts = ensure_utc(ts)
        d = self.local_date(ts)
        if self.is_session(d) and self.session(d).close <= ts:
            return d
        return self.previous_session(d)

    # -- bar conventions -------------------------------------------------------------

    @staticmethod
    def daily_bar_timestamp(d: date) -> datetime:
        return datetime.combine(d, time(0, 0), tzinfo=NY).astimezone(UTC)

    def bar_available_at(self, ts: datetime, timeframe: Timeframe) -> datetime:
        """When a bar starting at ``ts`` is complete and may be used for decisions."""
        ts = ensure_utc(ts)
        if timeframe is Timeframe.DAY_1:
            d = self.local_date(ts)
            if self.is_session(d):
                return self.session(d).close
            return _utc(d, REGULAR_CLOSE)
        return ts + timeframe.duration

    def expected_intraday_bars(
        self, d: date, timeframe: Timeframe, extended_hours: bool = False
    ) -> list[datetime]:
        """Bar start timestamps a complete intraday series would contain for session ``d``.

        Bars are aligned to the timeframe from the session (or pre-market) open,
        except hourly bars which providers align to clock hours.
        """
        if not timeframe.is_intraday:
            raise ValueError("expected_intraday_bars requires an intraday timeframe")
        s = self.session(d)
        start = s.pre_market_open if extended_hours else s.open
        end = s.after_hours_close if extended_hours else s.close
        step = timeframe.duration
        if timeframe is Timeframe.HOUR_1:
            start = start.replace(minute=0)
        out: list[datetime] = []
        cur = start
        while cur < end:
            out.append(cur)
            cur += step
        return out


_DEFAULT = TradingCalendar()


def get_calendar() -> TradingCalendar:
    return _DEFAULT
