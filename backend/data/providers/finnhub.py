"""Finnhub API (https://finnhub.io/docs/api).

Auth: ``X-Finnhub-Token`` header. ``/quote`` returns the last trade price, not a
bid/ask. ``/stock/candle`` requires a paid plan and is split-adjusted only.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, datetime
from typing import Any

from backend.core.calendar import TradingCalendar
from backend.core.clock import Clock
from backend.core.enums import Adjustment, Capability, EarningsTime, Timeframe
from backend.core.errors import (
    CapabilityNotSupportedError,
    ProviderNotFoundError,
    ProviderRequestError,
)
from backend.data.models import Bar, EarningsRecord, InstrumentInfo, NewsItem, Quote
from backend.data.providers.base import MarketDataProvider, from_epoch_s, to_date, to_float
from backend.data.providers.http import ProviderHTTPClient

_RESOLUTIONS = {
    Timeframe.MIN_1: "1",
    Timeframe.MIN_5: "5",
    Timeframe.MIN_15: "15",
    Timeframe.HOUR_1: "60",
    Timeframe.DAY_1: "D",
}
_EARNINGS_TIME = {
    "bmo": EarningsTime.BEFORE_OPEN,
    "amc": EarningsTime.AFTER_CLOSE,
    "dmh": EarningsTime.DURING_MARKET,
}


class FinnhubProvider(MarketDataProvider):
    name = "finnhub"
    capabilities = frozenset(
        {
            Capability.BARS,
            Capability.QUOTES,
            Capability.NEWS,
            Capability.EARNINGS,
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
        rate_per_minute: float = 55,
        timeout: float = 30.0,
        max_retries: int = 4,
        http: ProviderHTTPClient | None = None,
    ):
        http = http or ProviderHTTPClient(
            self.name,
            base_url,
            headers={"X-Finnhub-Token": api_key},
            rate_per_minute=rate_per_minute,
            timeout=timeout,
            max_retries=max_retries,
        )
        super().__init__(clock=clock, calendar=calendar, latency=latency, http=http)

    def _get(self, path: str, params: dict[str, Any]) -> Any:
        assert self.http is not None
        return self.http.get_json(path, params)

    def get_bars(
        self,
        symbol: str,
        timeframe: Timeframe,
        start: datetime,
        end: datetime,
        adjustment: Adjustment,
    ) -> list[Bar]:
        if adjustment is not Adjustment.SPLIT:
            raise CapabilityNotSupportedError("finnhub candles are split-adjusted only")
        data = self._get(
            "/stock/candle",
            {
                "symbol": symbol,
                "resolution": _RESOLUTIONS[timeframe],
                "from": int(start.timestamp()),
                "to": int(end.timestamp()),
            },
        )
        status = data.get("s")
        if status == "no_data":
            return []
        if status != "ok":
            raise ProviderRequestError(self.name, f"unexpected candle status {status!r}")
        columns = [data.get(k) or [] for k in ("t", "o", "h", "l", "c", "v")]
        if len({len(c) for c in columns}) != 1:
            raise ProviderRequestError(self.name, "candle arrays have different lengths")
        bars: list[Bar] = []
        for t, o, h, low, c, v in zip(*columns, strict=True):
            ts = from_epoch_s(t)
            if timeframe is Timeframe.DAY_1:
                # Daily candles are stamped 00:00 UTC of the session date.
                ts = self.calendar.daily_bar_timestamp(ts.date())
            bars.append(
                Bar(
                    symbol=symbol,
                    timeframe=timeframe,
                    ts=ts,
                    open=float(o),
                    high=float(h),
                    low=float(low),
                    close=float(c),
                    volume=float(v),
                    provider=self.name,
                    adjustment=adjustment,
                )
            )
        return bars

    def get_latest_quote(self, symbol: str) -> Quote:
        data = self._get("/quote", {"symbol": symbol})
        price = to_float(data.get("c"))
        ts = data.get("t")
        if not price or not ts:
            raise ProviderNotFoundError(self.name, f"no quote for {symbol}")
        return Quote(
            symbol=symbol,
            ts=from_epoch_s(ts),
            provider=self.name,
            feed_type=self.live_feed_type(),
            received_at=self.clock.now(),
            last=price,
        )

    def get_news(
        self, symbols: Sequence[str], start: datetime, end: datetime, limit: int = 1000
    ) -> list[NewsItem]:
        items: list[NewsItem] = []
        for symbol in symbols:
            data = self._get(
                "/company-news",
                {"symbol": symbol, "from": start.date().isoformat(), "to": end.date().isoformat()},
            )
            for n in data or []:
                published = from_epoch_s(n["datetime"])
                if not (start <= published <= end):
                    continue
                related = [s.strip().upper() for s in str(n.get("related") or symbol).split(",")]
                items.append(
                    NewsItem(
                        provider=self.name,
                        provider_id=str(n["id"]),
                        headline=str(n.get("headline") or "").strip(),
                        published_at=published,
                        symbols=tuple(s for s in related if s),
                        summary=n.get("summary") or None,
                        url=n.get("url") or None,
                        source=n.get("source") or None,
                    )
                )
        return items

    def get_earnings(self, symbols: Sequence[str], start: date, end: date) -> list[EarningsRecord]:
        records: list[EarningsRecord] = []
        for symbol in symbols:
            data = self._get(
                "/calendar/earnings",
                {"symbol": symbol, "from": start.isoformat(), "to": end.isoformat()},
            )
            for e in data.get("earningsCalendar") or []:
                report_date = to_date(e.get("date"))
                if report_date is None:
                    continue
                records.append(
                    EarningsRecord(
                        symbol=str(e.get("symbol") or symbol).upper(),
                        provider=self.name,
                        report_date=report_date,
                        time_of_day=_EARNINGS_TIME.get(
                            str(e.get("hour") or ""), EarningsTime.UNKNOWN
                        ),
                        fiscal_year=int(e["year"]) if e.get("year") else None,
                        fiscal_quarter=int(e["quarter"]) if e.get("quarter") else None,
                        eps_estimate=to_float(e.get("epsEstimate")),
                        eps_actual=to_float(e.get("epsActual")),
                        revenue_estimate=to_float(e.get("revenueEstimate")),
                        revenue_actual=to_float(e.get("revenueActual")),
                    )
                )
        return records

    def get_instrument(self, symbol: str) -> InstrumentInfo:
        data = self._get("/stock/profile2", {"symbol": symbol})
        if not data:
            raise ProviderNotFoundError(self.name, f"unknown ticker {symbol}")
        return InstrumentInfo(
            symbol=symbol,
            provider=self.name,
            name=data.get("name"),
            exchange=data.get("exchange"),
            industry=data.get("finnhubIndustry"),
            currency=str(data.get("currency") or "USD").upper(),
            listed_date=to_date(data.get("ipo")),
        )
