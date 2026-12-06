"""Read-side market data service used by the API and (later) strategies."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime

import pandas as pd

from backend.core.cache import Cache
from backend.core.calendar import TradingCalendar
from backend.core.clock import Clock
from backend.core.config import TradingConfig, normalize_symbol
from backend.core.enums import Adjustment, Capability, DataFeedType, IssueSeverity, Timeframe
from backend.data.models import Quote
from backend.data.providers.registry import ProviderRegistry
from backend.data.quality import Freshness, bar_series_freshness, missing_intraday, missing_sessions
from backend.data.validation import ValidationIssue, validate_quote
from backend.database.models import PriceBar
from backend.database.repositories.market import BarRepository, InstrumentRepository
from backend.database.session import Database

QUOTE_CACHE_SECONDS = 5.0


@dataclass(frozen=True)
class QuoteResult:
    quote: Quote
    issues: list[ValidationIssue]
    from_cache: bool
    age_seconds: float

    @property
    def usable(self) -> bool:
        return not any(i.severity is IssueSeverity.ERROR for i in self.issues)

    @property
    def is_stale(self) -> bool:
        return self.quote.feed_type is DataFeedType.HISTORICAL or any(
            i.code == "stale_quote" for i in self.issues
        )


class MarketDataService:
    def __init__(
        self,
        db: Database,
        registry: ProviderRegistry,
        config: TradingConfig,
        clock: Clock,
        calendar: TradingCalendar,
        cache: Cache,
    ):
        self.db = db
        self.registry = registry
        self.config = config
        self.clock = clock
        self.calendar = calendar
        self.cache = cache

    def latest_quote(
        self, symbol: str, provider: str | None = None, use_cache: bool = True
    ) -> QuoteResult:
        symbol = normalize_symbol(symbol)
        prov = self.registry.get(Capability.QUOTES, provider)
        key = f"quote:{prov.name}:{symbol}"
        quote: Quote | None = None
        from_cache = False
        if use_cache:
            cached = self.cache.get_json(key)
            if cached:
                quote = Quote.from_dict(cached)
                from_cache = True
        if quote is None:
            quote = prov.get_latest_quote(symbol)
            self.cache.set_json(key, quote.to_dict(), ttl_seconds=QUOTE_CACHE_SECONDS)
        now = self.clock.now()
        issues = validate_quote(quote, now=now, quality=self.config.data.quality)
        return QuoteResult(quote, issues, from_cache, quote.age_seconds(now))

    def bars(
        self,
        symbol: str,
        timeframe: Timeframe,
        adjustment: Adjustment,
        start: datetime | None = None,
        end: datetime | None = None,
        as_of: datetime | None = None,
        limit: int | None = None,
    ) -> list[PriceBar]:
        with self.db.session() as s:
            inst = InstrumentRepository(s).get(normalize_symbol(symbol))
            if inst is None:
                return []
            return BarRepository(s).get(inst.id, timeframe, adjustment, start, end, as_of, limit)

    def bars_frame(self, *args, **kwargs) -> pd.DataFrame:
        symbol = normalize_symbol(args[0] if args else kwargs.pop("symbol"))
        rest = args[1:]
        with self.db.session() as s:
            inst = InstrumentRepository(s).get(symbol)
            if inst is None:
                return pd.DataFrame()
            return BarRepository(s).get_frame(inst.id, *rest, **kwargs)

    def freshness(self, symbol: str, timeframe: Timeframe, adjustment: Adjustment) -> Freshness:
        with self.db.session() as s:
            inst = InstrumentRepository(s).get(normalize_symbol(symbol))
            latest = BarRepository(s).latest_ts(inst.id, timeframe, adjustment) if inst else None
        return bar_series_freshness(
            latest, timeframe, self.clock.now(), self.calendar, self.config.data.quality
        )

    def gaps(
        self, symbol: str, timeframe: Timeframe, adjustment: Adjustment, start: date, end: date
    ) -> dict:
        start_ts = self.calendar.daily_bar_timestamp(start)
        end_ts = self.calendar.daily_bar_timestamp(end) + pd.Timedelta(days=1).to_pytimedelta()
        with self.db.session() as s:
            inst = InstrumentRepository(s).get(normalize_symbol(symbol))
            stamps = (
                BarRepository(s).timestamps(inst.id, timeframe, adjustment, start_ts, end_ts)
                if inst
                else []
            )
            listed = inst.listed_date if inst else None
            delisted = inst.delisted_date if inst else None
        if timeframe is Timeframe.DAY_1:
            dates = [self.calendar.local_date(ts) for ts in stamps]
            missing = missing_sessions(dates, start, end, self.calendar, listed, delisted)
            return {
                "expected_sessions": len(
                    missing_sessions([], start, end, self.calendar, listed, delisted)
                ),
                "stored": len(dates),
                "missing": [d.isoformat() for d in missing],
            }
        per_day = missing_intraday(
            stamps,
            start,
            end,
            timeframe,
            self.calendar,
            self.config.data.quality.allow_extended_hours,
        )
        return {
            "stored": len(stamps),
            "missing_by_session": {d.isoformat(): n for d, n in per_day.items()},
        }
