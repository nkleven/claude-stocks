"""Market data provider interface.

A provider declares the capabilities it supports. Unsupported operations raise
``CapabilityNotSupportedError``. Providers return domain objects only.
"""

from __future__ import annotations

from abc import ABC
from collections.abc import Sequence
from datetime import UTC, date, datetime, time
from typing import Any, ClassVar

from backend.core.calendar import NY, TradingCalendar
from backend.core.clock import Clock
from backend.core.enums import Adjustment, Capability, DataFeedType, Timeframe
from backend.core.errors import CapabilityNotSupportedError
from backend.data.models import (
    Bar,
    EarningsRecord,
    EconomicObservationRecord,
    FinancialStatementRecord,
    InstrumentInfo,
    NewsItem,
    Quote,
    UniverseAsset,
)
from backend.data.providers.http import ProviderHTTPClient


class MarketDataProvider(ABC):
    name: ClassVar[str]
    capabilities: ClassVar[frozenset[Capability]]

    def __init__(
        self,
        *,
        clock: Clock,
        calendar: TradingCalendar,
        latency: str = "delayed",
        http: ProviderHTTPClient | None = None,
    ):
        self.clock = clock
        self.calendar = calendar
        self.latency = latency
        self.http = http

    # -- capability helpers ----------------------------------------------------------

    def supports(self, capability: Capability) -> bool:
        return capability in self.capabilities

    def _unsupported(self, what: str) -> CapabilityNotSupportedError:
        return CapabilityNotSupportedError(f"provider '{self.name}' does not support {what}")

    def live_feed_type(self) -> DataFeedType:
        return DataFeedType.REALTIME if self.latency == "realtime" else DataFeedType.DELAYED

    def status(self) -> dict[str, Any]:
        breaker = self.http.breaker if self.http else None
        return {
            "name": self.name,
            "capabilities": sorted(c.value for c in self.capabilities),
            "latency": self.latency,
            "circuit": breaker.state.value if breaker else "n/a",
            "consecutive_failures": breaker.consecutive_failures if breaker else 0,
        }

    def close(self) -> None:
        if self.http is not None:
            self.http.close()

    # -- operations (override what the provider supports) ----------------------------

    def get_bars(
        self,
        symbol: str,
        timeframe: Timeframe,
        start: datetime,
        end: datetime,
        adjustment: Adjustment,
    ) -> list[Bar]:
        raise self._unsupported("bars")

    def get_latest_quote(self, symbol: str) -> Quote:
        raise self._unsupported("quotes")

    def get_news(
        self, symbols: Sequence[str], start: datetime, end: datetime, limit: int = 1000
    ) -> list[NewsItem]:
        raise self._unsupported("news")

    def get_earnings(self, symbols: Sequence[str], start: date, end: date) -> list[EarningsRecord]:
        raise self._unsupported("earnings")

    def get_financials(self, symbol: str) -> list[FinancialStatementRecord]:
        raise self._unsupported("financial statements")

    def get_economic_series(self, series_id: str) -> list[EconomicObservationRecord]:
        raise self._unsupported("economic data")

    def get_instrument(self, symbol: str) -> InstrumentInfo:
        raise self._unsupported("instrument metadata")

    def list_assets(self) -> list[UniverseAsset]:
        """Discover current US listings; no historical membership is implied."""
        raise self._unsupported("US asset discovery")


# -- parsing helpers shared by providers --------------------------------------------


def parse_rfc3339(value: str) -> datetime:
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    # Trim sub-microsecond precision (Alpaca sends nanoseconds).
    if "." in text:
        head, _, rest = text.partition(".")
        frac = ""
        tz = ""
        for i, ch in enumerate(rest):
            if not ch.isdigit():
                frac, tz = rest[:i], rest[i:]
                break
        else:
            frac = rest
        text = f"{head}.{frac[:6].ljust(6, '0')}{tz}"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        raise ValueError(f"timestamp without timezone: {value!r}")
    return dt.astimezone(UTC)


def from_epoch_ms(value: float) -> datetime:
    return datetime.fromtimestamp(value / 1000.0, tz=UTC)


def from_epoch_s(value: float) -> datetime:
    return datetime.fromtimestamp(value, tz=UTC)


def ny_datetime(d: date, t: time) -> datetime:
    return datetime.combine(d, t, tzinfo=NY).astimezone(UTC)


def to_float(value: Any) -> float | None:
    """Parse provider numerics; 'None', '', '.', '-' and nulls become None."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if text in {"", ".", "-", "None", "null", "N/A", "NaN"}:
        return None
    try:
        return float(text.rstrip("%"))
    except ValueError:
        return None


def to_date(value: Any) -> date | None:
    if not value or value == "None":
        return None
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None
