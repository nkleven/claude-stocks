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
