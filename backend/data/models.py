"""Provider-independent market data domain objects.

Every provider converts its responses into these types; nothing downstream depends on
a provider's wire format. Each object records its ``provider`` and, where relevant,
its latency class (``feed_type``) and when it became available (``available_at``).
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

from backend.core.enums import (
    Adjustment,
    DataFeedType,
    EarningsTime,
    StatementType,
    Timeframe,
)


@dataclass(frozen=True, slots=True)
class Bar:
    symbol: str
    timeframe: Timeframe
    ts: datetime  # bar start, aware UTC
    open: float
    high: float
    low: float
    close: float
    volume: float
    provider: str
    adjustment: Adjustment = Adjustment.RAW
    vwap: float | None = None
    trade_count: int | None = None
    feed_type: DataFeedType = DataFeedType.HISTORICAL
    available_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class Quote:
    symbol: str
    ts: datetime  # provider timestamp of the quote / last trade, aware UTC
    provider: str
    feed_type: DataFeedType
    received_at: datetime
    bid: float | None = None
    ask: float | None = None
    bid_size: float | None = None
    ask_size: float | None = None
    last: float | None = None  # last trade price, when the provider gives no bid/ask

    @property
    def mid(self) -> float | None:
        if self.bid and self.ask and self.bid > 0 and self.ask > 0:
            return (self.bid + self.ask) / 2
        return None

    @property
    def spread(self) -> float | None:
        if self.bid is not None and self.ask is not None:
            return self.ask - self.bid
        return None

    @property
    def spread_pct(self) -> float | None:
        mid = self.mid
        spread = self.spread
        if mid and spread is not None:
            return spread / mid
        return None

    @property
    def reference_price(self) -> float | None:
        """Mid if a two-sided quote exists, else last trade."""
        mid = self.mid
        if mid is not None and math.isfinite(mid):
            return mid
        return self.last

    def age_seconds(self, now: datetime) -> float:
        return (now - self.ts).total_seconds()

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "ts": self.ts.isoformat(),
            "provider": self.provider,
            "feed_type": self.feed_type.value,
            "received_at": self.received_at.isoformat(),
            "bid": self.bid,
            "ask": self.ask,
            "bid_size": self.bid_size,
            "ask_size": self.ask_size,
            "last": self.last,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Quote:
        return cls(
            symbol=data["symbol"],
            ts=datetime.fromisoformat(data["ts"]),
            provider=data["provider"],
            feed_type=DataFeedType(data["feed_type"]),
            received_at=datetime.fromisoformat(data["received_at"]),
            bid=data.get("bid"),
            ask=data.get("ask"),
            bid_size=data.get("bid_size"),
            ask_size=data.get("ask_size"),
            last=data.get("last"),
        )


@dataclass(frozen=True, slots=True)
class NewsItem:
    provider: str
    provider_id: str
    headline: str
    published_at: datetime
    symbols: tuple[str, ...] = ()
    summary: str | None = None
    url: str | None = None
    source: str | None = None
    author: str | None = None
    provider_sentiment: dict[str, Any] | None = None
    available_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class EarningsRecord:
    symbol: str
    provider: str
    report_date: date
    time_of_day: EarningsTime = EarningsTime.UNKNOWN
    fiscal_year: int | None = None
    fiscal_quarter: int | None = None
    fiscal_period_end: date | None = None
    eps_estimate: float | None = None
    eps_actual: float | None = None
    revenue_estimate: float | None = None
    revenue_actual: float | None = None


@dataclass(frozen=True, slots=True)
class FinancialStatementRecord:
    symbol: str
    provider: str
    statement_type: StatementType
    fiscal_period: str  # Q1..Q4, FY, TTM
    period_end: date
    available_at: datetime
    available_at_estimated: bool
    line_items: dict[str, Any] = field(default_factory=dict)
    fiscal_year: int | None = None
    period_start: date | None = None
    filed_date: date | None = None
    currency: str | None = None


@dataclass(frozen=True, slots=True)
class EconomicObservationRecord:
    series_id: str
    observation_date: date
    value: float | None
    provider: str
    available_at: datetime
    available_at_estimated: bool
    unit: str | None = None


@dataclass(frozen=True, slots=True)
class InstrumentInfo:
    symbol: str
    provider: str
    name: str | None = None
    exchange: str | None = None
    asset_class: str = "us_equity"
    instrument_type: str | None = None
    sector: str | None = None
    industry: str | None = None
    currency: str = "USD"
    is_active: bool = True
    listed_date: date | None = None
    delisted_date: date | None = None


@dataclass(frozen=True, slots=True)
class UniverseAsset:
    """Current reference metadata and read-only account eligibility.

    None means the provider does not establish that fact. In particular,
    Alpaca's us_equity class does not distinguish common stocks, ETFs or ADRs.
    """

    instrument: InstrumentInfo
    tradable: bool | None = None
    halted: bool | None = None
