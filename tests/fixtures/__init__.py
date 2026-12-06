"""Test helpers.

SYNTHETIC DATA ONLY. Prices generated here are random walks used to exercise code
paths. They are not market data, never stored outside test databases, and must never
be presented as real prices or used for performance claims.
"""

from __future__ import annotations

import random
from collections.abc import Sequence
from datetime import date, datetime

from backend.core.calendar import TradingCalendar
from backend.core.enums import Adjustment, Capability, Timeframe
from backend.core.errors import ProviderError
from backend.data.models import (
    Bar,
    EarningsRecord,
    EconomicObservationRecord,
    FinancialStatementRecord,
    InstrumentInfo,
    NewsItem,
    Quote,
)
from backend.data.providers.base import MarketDataProvider


def synthetic_daily_bars(
    symbol: str,
    start: date,
    end: date,
    calendar: TradingCalendar,
    *,
    seed: int = 7,
    start_price: float = 100.0,
    adjustment: Adjustment = Adjustment.ALL,
    provider: str = "fake",
    scale: float = 1.0,
) -> list[Bar]:
    """Deterministic synthetic daily bars on real trading sessions (test use only)."""
    rng = random.Random(f"{symbol}-{seed}")
    price = start_price
    bars = []
    for d in calendar.sessions(start, end):
        o = price
        c = max(1.0, o * (1 + rng.uniform(-0.02, 0.02)))
        h = max(o, c) * (1 + rng.uniform(0, 0.01))
        low = min(o, c) * (1 - rng.uniform(0, 0.01))
        bars.append(
            Bar(
                symbol=symbol,
                timeframe=Timeframe.DAY_1,
                ts=calendar.daily_bar_timestamp(d),
                open=round(o * scale, 4),
                high=round(h * scale, 4),
                low=round(low * scale, 4),
                close=round(c * scale, 4),
                volume=float(rng.randint(1_000_000, 5_000_000)),
                provider=provider,
                adjustment=adjustment,
            )
        )
        price = c
    return bars


class FakeProvider(MarketDataProvider):
    """In-memory provider for ingestion and API tests."""

    name = "fake"
    capabilities = frozenset(Capability)

    def __init__(self, clock, calendar, latency: str = "realtime"):
        super().__init__(clock=clock, calendar=calendar, latency=latency)
        self.bars: dict[str, list[Bar]] = {}
        self.errors: dict[str, Exception] = {}
        self.calls: list[tuple] = []
        self.quotes: dict[str, Quote] = {}
        self.news: list[NewsItem] = []
        self.earnings: list[EarningsRecord] = []
        self.financials: dict[str, list[FinancialStatementRecord]] = {}
        self.economic: dict[str, list[EconomicObservationRecord]] = {}
        self.instruments: dict[str, InstrumentInfo] = {}

    def _maybe_fail(self, key: str) -> None:
        if key in self.errors:
            raise self.errors[key]

    def get_bars(self, symbol, timeframe, start, end, adjustment) -> list[Bar]:
        self.calls.append(("bars", symbol, start, end))
        self._maybe_fail(symbol)
        return [
            b
            for b in self.bars.get(symbol, [])
            if start <= b.ts <= end and b.timeframe is timeframe and b.adjustment is adjustment
        ]

    def get_latest_quote(self, symbol) -> Quote:
        self.calls.append(("quote", symbol))
        self._maybe_fail(symbol)
        if symbol not in self.quotes:
            raise ProviderError(self.name, f"no quote for {symbol}")
        return self.quotes[symbol]

    def get_news(self, symbols: Sequence[str], start: datetime, end: datetime, limit=1000):
        self.calls.append(("news", tuple(symbols)))
        return [n for n in self.news if start <= n.published_at <= end]

    def get_earnings(self, symbols, start, end):
        self._maybe_fail(symbols[0])
        return [e for e in self.earnings if e.symbol in symbols and start <= e.report_date <= end]

    def get_financials(self, symbol):
        self._maybe_fail(symbol)
        return self.financials.get(symbol, [])

    def get_economic_series(self, series_id):
        self._maybe_fail(series_id)
        return self.economic.get(series_id, [])

    def get_instrument(self, symbol):
        self._maybe_fail(symbol)
        return self.instruments[symbol]


def session_dates(calendar: TradingCalendar, start: date, count: int) -> list[date]:
    """The first ``count`` trading sessions on or after ``start``."""
    out: list[date] = []
    d = calendar.next_session(start, inclusive=True)
    while len(out) < count:
        out.append(d)
        d = calendar.next_session(d)
    return out


def frame_from_closes(
    closes: Sequence[float],
    calendar: TradingCalendar,
    *,
    start: date = date(2020, 1, 2),
    volumes: Sequence[float] | None = None,
    spread: float = 0.005,
):
    """Daily bar DataFrame (SYNTHETIC, test use only) following an explicit close path.

    open = previous close; high/low extend ``spread`` beyond the body. Indexed by
    the daily bar timestamp with ``available_at`` = session close, like stored bars.
    """
    import pandas as pd

    days = session_dates(calendar, start, len(closes))
    vols = list(volumes) if volumes is not None else [1_000_000.0] * len(closes)
    rows = []
    prev = float(closes[0])
    for d, c, v in zip(days, closes, vols, strict=True):
        o, c = prev, float(c)
        rows.append(
            {
                "open": o,
                "high": max(o, c) * (1 + spread),
                "low": min(o, c) * (1 - spread),
                "close": c,
                "volume": float(v),
                "vwap": None,
                "trade_count": None,
                "available_at": calendar.session(d).close,
            }
        )
        prev = c
    index = pd.DatetimeIndex([calendar.daily_bar_timestamp(d) for d in days], name="ts")
    return pd.DataFrame(rows, index=index)


def frame_from_ohlc(
    rows: Sequence[tuple[float, float, float, float]],
    calendar: TradingCalendar,
    *,
    start: date = date(2020, 1, 2),
    volume: float = 1_000_000.0,
):
    """Daily bars (SYNTHETIC, test use only) from explicit (open, high, low, close) rows."""
    import pandas as pd

    days = session_dates(calendar, start, len(rows))
    data = [
        {
            "open": float(o),
            "high": float(h),
            "low": float(lo),
            "close": float(c),
            "volume": volume,
            "vwap": None,
            "trade_count": None,
            "available_at": calendar.session(d).close,
        }
        for d, (o, h, lo, c) in zip(days, rows, strict=True)
    ]
    index = pd.DatetimeIndex([calendar.daily_bar_timestamp(d) for d in days], name="ts")
    return pd.DataFrame(data, index=index)


def random_walk_frame(
    calendar: TradingCalendar,
    count: int,
    *,
    seed: int = 1,
    start: date = date(2018, 1, 2),
    start_price: float = 100.0,
    drift: float = 0.0,
    volatility: float = 0.015,
):
    """Geometric random-walk daily bars (SYNTHETIC, test use only)."""
    import numpy as np

    rng = np.random.default_rng(seed)
    returns = rng.normal(drift, volatility, count)
    closes = start_price * np.exp(np.cumsum(returns))
    volumes = rng.integers(500_000, 3_000_000, count).astype(float)
    frame = frame_from_closes(closes, calendar, start=start, volumes=volumes)
    wiggle = rng.uniform(0.0, 0.01, (count, 2))
    frame["high"] = frame[["open", "close"]].max(axis=1) * (1 + wiggle[:, 0])
    frame["low"] = frame[["open", "close"]].min(axis=1) * (1 - wiggle[:, 1])
    return frame


def start_for(calendar: TradingCalendar, end: date, count: int) -> date:
    """The session date ``count - 1`` sessions before ``end`` (so ``count`` sessions end at it)."""
    d = calendar.previous_session(end, inclusive=True)
    for _ in range(count - 1):
        d = calendar.previous_session(d)
    return d


def store_frame(db, symbol: str, frame, now: datetime, provider: str = "synthetic-test") -> int:
    """Write a synthetic bar frame (from ``frame_from_closes``) to the test database.

    ``provider`` labels the rows; keep the default unless a test is specifically
    about how non-synthetic provenance is reported.
    """
    from backend.database.repositories.market import BarRepository, InstrumentRepository

    bars = [
        Bar(
            symbol=symbol,
            timeframe=Timeframe.DAY_1,
            ts=ts.to_pydatetime(),
            open=float(row.open),
            high=float(row.high),
            low=float(row.low),
            close=float(row.close),
            volume=float(row.volume),
            provider=provider,
            adjustment=Adjustment.ALL,
        )
        for ts, row in frame.iterrows()
    ]
    with db.session() as s:
        inst = InstrumentRepository(s).get_or_create(symbol, now)
        available = [a.to_pydatetime() for a in frame["available_at"]]
        return BarRepository(s).upsert(inst.id, bars, available, now)


def ar1_frame(
    calendar: TradingCalendar,
    count: int,
    *,
    phi: float,
    seed: int = 1,
    start: date = date(2018, 1, 2),
    volatility: float = 0.015,
):
    """Daily bars whose log returns follow an AR(1) process, r[t] = phi * r[t-1] + noise
    (SYNTHETIC, test use only).

    With ``phi != 0`` the next return is partly predictable from the last one, so a
    model *should* find out-of-sample skill: used to check that the training
    pipeline can detect a real (injected) effect, never as evidence about markets.
    """
    import numpy as np

    rng = np.random.default_rng(seed)
    noise = rng.normal(0.0, volatility, count)
    returns = np.zeros(count)
    for t in range(1, count):
        returns[t] = phi * returns[t - 1] + noise[t]
    closes = 100.0 * np.exp(np.cumsum(returns))
    volumes = rng.integers(500_000, 3_000_000, count).astype(float)
    return frame_from_closes(closes, calendar, start=start, volumes=volumes)
