"""Polygon.io REST API (https://polygon.io/docs/stocks).

Auth: ``Authorization: Bearer <key>`` header (the key never goes in a URL).
Aggregates with ``adjusted=true`` are adjusted for splits only, not dividends, so this
provider serves ``Adjustment.RAW`` and ``Adjustment.SPLIT``. Responses with
``status: DELAYED`` are marked as delayed data.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, datetime, time, timedelta
from typing import Any
from urllib.parse import urljoin, urlsplit

from backend.core.calendar import TradingCalendar
from backend.core.clock import Clock
from backend.core.enums import Adjustment, Capability, DataFeedType, StatementType, Timeframe
from backend.core.errors import CapabilityNotSupportedError, ProviderError, ProviderNotFoundError
from backend.data.models import (
    Bar,
    FinancialStatementRecord,
    InstrumentInfo,
    NewsItem,
    Quote,
    UniverseAsset,
)
from backend.data.providers.base import (
    MarketDataProvider,
    from_epoch_ms,
    ny_datetime,
    parse_rfc3339,
    to_date,
    to_float,
)
from backend.data.providers.http import ProviderHTTPClient

_TIMESPANS = {
    Timeframe.MIN_1: (1, "minute"),
    Timeframe.MIN_5: (5, "minute"),
    Timeframe.MIN_15: (15, "minute"),
    Timeframe.HOUR_1: (1, "hour"),
    Timeframe.DAY_1: (1, "day"),
}
_STATEMENTS = {
    "income_statement": StatementType.INCOME,
    "balance_sheet": StatementType.BALANCE,
    "cash_flow_statement": StatementType.CASH_FLOW,
}
_MAX_PAGES = 1000
# Conservative publication lags when no filing date is reported.
QUARTERLY_FILING_LAG = timedelta(days=45)
ANNUAL_FILING_LAG = timedelta(days=90)


class PolygonProvider(MarketDataProvider):
    name = "polygon"
    capabilities = frozenset(
        {
            Capability.BARS,
            Capability.QUOTES,
            Capability.NEWS,
            Capability.FINANCIALS,
            Capability.INSTRUMENTS,
        }
    )

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str,
        clock: Clock,
        calendar: TradingCalendar,
        latency: str = "delayed",
        rate_per_minute: float = 5,
        timeout: float = 30.0,
        max_retries: int = 4,
        http: ProviderHTTPClient | None = None,
    ):
        http = http or ProviderHTTPClient(
            self.name,
            base_url,
            headers={"Authorization": f"Bearer {api_key}"},
            rate_per_minute=rate_per_minute,
            timeout=timeout,
            max_retries=max_retries,
        )
        super().__init__(clock=clock, calendar=calendar, latency=latency, http=http)
        self.base_url = base_url

    def _next_url(self, value: Any, seen: set[str]) -> str | None:
        if not value:
            return None
        if not isinstance(value, str):
            raise ProviderError(self.name, "invalid pagination URL")
        url = urljoin(self.base_url, value)
        target, origin = urlsplit(url), urlsplit(self.base_url)
        if (
            (target.scheme, target.netloc) != (origin.scheme, origin.netloc)
            or target.username
            or target.password
        ):
            raise ProviderError(self.name, "pagination URL outside configured provider")
        if url in seen:
            raise ProviderError(self.name, "pagination cycle")
        seen.add(url)
        return url

    def list_assets(self) -> list[UniverseAsset]:
        """Current US common-stock listings; account tradability is unknown."""
        rows = self._follow(
            "/v3/reference/tickers",
            {"market": "stocks", "locale": "us", "type": "CS", "limit": 1000, "sort": "ticker"},
        )
        assets: list[UniverseAsset] = []
        for row in rows:
            if not isinstance(row, dict) or not row.get("ticker"):
                raise ProviderError(self.name, "invalid US asset record")
            if (
                row.get("market") != "stocks"
                or row.get("locale") != "us"
                or row.get("type") != "CS"
            ):
                continue
            if not isinstance(row.get("active"), bool):
                raise ProviderError(self.name, "unknown US asset activity status")
            assets.append(
                UniverseAsset(
                    instrument=InstrumentInfo(
                        symbol=row["ticker"],
                        provider=self.name,
                        name=row.get("name"),
                        exchange=row.get("primary_exchange"),
                        instrument_type="CS",
                        currency=str(row.get("currency_name") or "usd").upper(),
                        is_active=row["active"],
                    )
                )
            )
        return assets

    def _follow(self, path: str, params: dict[str, Any] | None) -> list[dict[str, Any]]:
        """Fetch a result list following ``next_url`` pagination."""
        assert self.http is not None
        results: list[dict[str, Any]] = []
        url: str | None = path
        page_params = params
        seen = {urljoin(self.base_url, path)}
        for _ in range(_MAX_PAGES):
            data = self.http.get_json(url, page_params)
            if not isinstance(data, dict) or data.get("status") in {"ERROR", "NOT_AUTHORIZED"}:
                raise ProviderError(self.name, "invalid paginated response")
            rows = data.get("results") or []
            if not isinstance(rows, list):
                raise ProviderError(self.name, "invalid paginated records")
            results.extend(rows)
            url = self._next_url(data.get("next_url"), seen)
            if url is None:
                return results
            page_params = None  # next_url already carries the query (without the key)
        raise ProviderError(self.name, "pagination limit exhausted")

    def get_bars(
        self,
        symbol: str,
        timeframe: Timeframe,
        start: datetime,
        end: datetime,
        adjustment: Adjustment,
    ) -> list[Bar]:
        if adjustment is Adjustment.ALL:
            raise CapabilityNotSupportedError(
                "polygon aggregates are split-adjusted only; request adjustment 'split' or "
                "'raw', or route bars to a provider with dividend adjustment"
            )
        assert self.http is not None
        mult, span = _TIMESPANS[timeframe]
        path = (
            f"/v2/aggs/ticker/{symbol}/range/{mult}/{span}/"
            f"{int(start.timestamp() * 1000)}/{int(end.timestamp() * 1000)}"
        )
        params = {
            "adjusted": "true" if adjustment is Adjustment.SPLIT else "false",
            "sort": "asc",
            "limit": 50_000,
        }
        bars: list[Bar] = []
        url: str | None = path
        seen = {urljoin(self.base_url, path)}
        for _ in range(_MAX_PAGES):
            data = self.http.get_json(url, params)
            delayed = str(data.get("status", "")).upper() == "DELAYED"
            for r in data.get("results") or []:
                bars.append(
                    Bar(
                        symbol=symbol,
                        timeframe=timeframe,
                        ts=from_epoch_ms(r["t"]),
                        open=float(r["o"]),
                        high=float(r["h"]),
                        low=float(r["l"]),
                        close=float(r["c"]),
                        volume=float(r["v"]),
                        vwap=to_float(r.get("vw")),
                        trade_count=int(r["n"]) if r.get("n") is not None else None,
                        provider=self.name,
                        adjustment=adjustment,
                        feed_type=DataFeedType.DELAYED if delayed else DataFeedType.HISTORICAL,
                    )
                )
            url = self._next_url(data.get("next_url"), seen)
            if url is None:
                return bars
            params = None
        raise ProviderError(self.name, "pagination limit exhausted")

    def get_latest_quote(self, symbol: str) -> Quote:
        assert self.http is not None
        data = self.http.get_json(f"/v2/last/nbbo/{symbol}")
        r = data.get("results")
        if not r:
            raise ProviderNotFoundError(self.name, f"no quote for {symbol}")
        delayed = str(data.get("status", "")).upper() == "DELAYED"
        return Quote(
            symbol=symbol,
            ts=from_epoch_ms(r["t"] / 1_000_000),  # nanoseconds
            provider=self.name,
            feed_type=DataFeedType.DELAYED if delayed else self.live_feed_type(),
            received_at=self.clock.now(),
            bid=to_float(r.get("p")),
            ask=to_float(r.get("P")),
            bid_size=to_float(r.get("s")),
            ask_size=to_float(r.get("S")),
        )

    def get_news(
        self, symbols: Sequence[str], start: datetime, end: datetime, limit: int = 1000
    ) -> list[NewsItem]:
        items: list[NewsItem] = []
        for symbol in symbols:
            results = self._follow(
                "/v2/reference/news",
                {
                    "ticker": symbol,
                    "published_utc.gte": start.isoformat().replace("+00:00", "Z"),
                    "published_utc.lte": end.isoformat().replace("+00:00", "Z"),
                    "order": "asc",
                    "sort": "published_utc",
                    "limit": min(limit, 1000),
                },
            )
            for r in results:
                insights = r.get("insights")
                items.append(
                    NewsItem(
                        provider=self.name,
                        provider_id=str(r["id"]),
                        headline=str(r.get("title") or "").strip(),
                        published_at=parse_rfc3339(r["published_utc"]),
                        symbols=tuple(t.upper() for t in r.get("tickers") or []),
                        summary=r.get("description") or None,
                        url=r.get("article_url") or None,
                        source=(r.get("publisher") or {}).get("name"),
                        author=r.get("author") or None,
                        provider_sentiment={"insights": insights} if insights else None,
                    )
                )
        return items  # `limit` applies per symbol (Polygon's page size)

    def get_financials(self, symbol: str) -> list[FinancialStatementRecord]:
        records: list[FinancialStatementRecord] = []
        for timeframe in ("quarterly", "annual"):
            results = self._follow(
                "/vX/reference/financials",
                {"ticker": symbol, "timeframe": timeframe, "limit": 100, "order": "asc"},
            )
            for r in results:
                period_end = to_date(r.get("end_date"))
                if period_end is None:
                    continue
                filed = to_date(r.get("filing_date"))
                if filed is not None:
                    # Filing time of day is unknown: treat as available the next day.
                    available_at = ny_datetime(filed + timedelta(days=1), time(0, 0))
                    estimated = False
                else:
                    lag = QUARTERLY_FILING_LAG if timeframe == "quarterly" else ANNUAL_FILING_LAG
                    available_at = ny_datetime(period_end + lag, time(0, 0))
                    estimated = True
                fiscal_year = r.get("fiscal_year")
                for key, statement_type in _STATEMENTS.items():
                    section = (r.get("financials") or {}).get(key)
                    if not section:
                        continue
                    items = {
                        name: to_float(item.get("value"))
                        for name, item in section.items()
                        if isinstance(item, dict)
                    }
                    records.append(
                        FinancialStatementRecord(
                            symbol=symbol,
                            provider=self.name,
                            statement_type=statement_type,
                            fiscal_period=str(
                                r.get("fiscal_period") or ("FY" if timeframe == "annual" else "Q")
                            ),
                            period_end=period_end,
                            period_start=to_date(r.get("start_date")),
                            fiscal_year=int(fiscal_year)
                            if str(fiscal_year or "").isdigit()
                            else None,
                            filed_date=filed,
                            available_at=available_at,
                            available_at_estimated=estimated,
                            currency="USD",
                            line_items=items,
                        )
                    )
        return records

    def get_instrument(self, symbol: str) -> InstrumentInfo:
        assert self.http is not None
        data = self.http.get_json(f"/v3/reference/tickers/{symbol}")
        r = data.get("results")
        if not r:
            raise ProviderNotFoundError(self.name, f"unknown ticker {symbol}")
        delisted: date | None = None
        if r.get("delisted_utc"):
            delisted = parse_rfc3339(r["delisted_utc"]).date()
        return InstrumentInfo(
            symbol=symbol,
            provider=self.name,
            name=r.get("name"),
            exchange=r.get("primary_exchange"),
            asset_class="us_equity"
            if r.get("market") == "stocks"
            else str(r.get("market") or "unknown"),
            instrument_type=r.get("type"),
            industry=r.get("sic_description"),
            currency=str(r.get("currency_name") or "usd").upper(),
            is_active=bool(r.get("active", True)),
            listed_date=to_date(r.get("list_date")),
            delisted_date=delisted,
        )
