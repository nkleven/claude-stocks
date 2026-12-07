"""Alpaca Market Data API v2 (https://docs.alpaca.markets/docs/about-market-data-api).

Auth: ``APCA-API-KEY-ID`` / ``APCA-API-SECRET-KEY`` headers.
Feeds: ``iex`` (free, real-time, IEX venue only), ``sip`` (paid, all venues),
``delayed_sip`` (free, 15-minute delayed consolidated feed).
Daily bars are stamped at 00:00 America/New_York, matching our convention.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any

from backend.core.calendar import TradingCalendar
from backend.core.clock import Clock
from backend.core.enums import Adjustment, Capability, Timeframe
from backend.core.errors import ProviderError
from backend.data.models import Bar, InstrumentInfo, NewsItem, Quote, UniverseAsset
from backend.data.providers.base import MarketDataProvider, parse_rfc3339, to_float
from backend.data.providers.http import ProviderHTTPClient

_TIMEFRAMES = {
    Timeframe.MIN_1: "1Min",
    Timeframe.MIN_5: "5Min",
    Timeframe.MIN_15: "15Min",
    Timeframe.HOUR_1: "1Hour",
    Timeframe.DAY_1: "1Day",
}
_ADJUSTMENTS = {Adjustment.RAW: "raw", Adjustment.SPLIT: "split", Adjustment.ALL: "all"}
_MAX_PAGES = 10_000


def _iso(dt: datetime) -> str:
    return dt.isoformat().replace("+00:00", "Z")


class AlpacaProvider(MarketDataProvider):
    name = "alpaca"
    capabilities = frozenset({Capability.BARS, Capability.QUOTES, Capability.NEWS})

    def __init__(
        self,
        *,
        key_id: str,
        secret_key: str,
        base_url: str,
        feed: str,
        clock: Clock,
        calendar: TradingCalendar,
        latency: str = "realtime",
        rate_per_minute: float = 180,
        timeout: float = 30.0,
        max_retries: int = 4,
        http: ProviderHTTPClient | None = None,
        assets_url: str = "https://paper-api.alpaca.markets",
        assets_http: ProviderHTTPClient | None = None,
    ):
        http = http or ProviderHTTPClient(
            self.name,
            base_url,
            headers={"APCA-API-KEY-ID": key_id, "APCA-API-SECRET-KEY": secret_key},
            rate_per_minute=rate_per_minute,
            timeout=timeout,
            max_retries=max_retries,
        )
        # The delayed SIP feed is delayed whatever the configuration says.
        if feed == "delayed_sip":
            latency = "delayed"
        super().__init__(clock=clock, calendar=calendar, latency=latency, http=http)
        self.feed = feed
        self.assets_http = assets_http or ProviderHTTPClient(
            self.name,
            assets_url,
            headers={"APCA-API-KEY-ID": key_id, "APCA-API-SECRET-KEY": secret_key},
            rate_per_minute=rate_per_minute,
            timeout=timeout,
            max_retries=max_retries,
        )

    def close(self) -> None:
        super().close()
        self.assets_http.close()

    def list_assets(self) -> list[UniverseAsset]:
        """Read paper account asset eligibility with market-data credentials only.

        The assets endpoint is not paginated. us_equity includes ETFs and ADRs;
        instrument type and halt state remain unknown rather than inferred.
        """
        data = self.assets_http.get_json("/v2/assets", {"asset_class": "us_equity"})
        if not isinstance(data, list):
            raise ProviderError(self.name, "invalid US assets response")
        assets: list[UniverseAsset] = []
        for row in data:
            if not isinstance(row, dict) or not row.get("symbol"):
                raise ProviderError(self.name, "invalid US asset record")
            if row.get("class") != "us_equity":
                continue
            status = row.get("status")
            if status not in {"active", "inactive"}:
                raise ProviderError(self.name, "unknown US asset activity status")
            assets.append(
                UniverseAsset(
                    instrument=InstrumentInfo(
                        symbol=row["symbol"],
                        provider=self.name,
                        name=row.get("name"),
                        exchange=row.get("exchange"),
                        instrument_type=None,
                        is_active=status == "active",
                    ),
                    tradable=row.get("tradable") if isinstance(row.get("tradable"), bool) else None,
                    halted=None,
                )
            )
        return assets

    def _paged(self, path: str, params: dict[str, Any], key: str) -> list[Any]:
        assert self.http is not None
        items: list[Any] = []
        token: str | None = None
        seen: set[str] = set()
        for _ in range(_MAX_PAGES):
            page_params = dict(params)
            if token:
                page_params["page_token"] = token
            data = self.http.get_json(path, page_params)
            if not isinstance(data, dict):
                raise ProviderError(self.name, "invalid paginated response")
            chunk = data.get(key) or []
            if not isinstance(chunk, list):
                raise ProviderError(self.name, "invalid paginated records")
            items.extend(chunk)
            token = data.get("next_page_token")
            if not token:
                return items
            if not isinstance(token, str):
                raise ProviderError(self.name, "invalid pagination token")
            if token in seen:
                raise ProviderError(self.name, "pagination cycle")
            seen.add(token)
        raise ProviderError(self.name, "pagination limit exhausted")

    def get_bars(
        self,
        symbol: str,
        timeframe: Timeframe,
        start: datetime,
        end: datetime,
        adjustment: Adjustment,
    ) -> list[Bar]:
        raw = self._paged(
            f"/v2/stocks/{symbol}/bars",
            {
                "timeframe": _TIMEFRAMES[timeframe],
                "start": _iso(start),
                "end": _iso(end),
                "adjustment": _ADJUSTMENTS[adjustment],
                "feed": self.feed,
                "limit": 10_000,
                "sort": "asc",
            },
            "bars",
        )
        bars: list[Bar] = []
        for b in raw:
            bars.append(
                Bar(
                    symbol=symbol,
                    timeframe=timeframe,
                    ts=parse_rfc3339(b["t"]),
                    open=float(b["o"]),
                    high=float(b["h"]),
                    low=float(b["l"]),
                    close=float(b["c"]),
                    volume=float(b["v"]),
                    vwap=to_float(b.get("vw")),
                    trade_count=int(b["n"]) if b.get("n") is not None else None,
                    provider=self.name,
                    adjustment=adjustment,
                )
            )
        return bars

    def get_latest_quote(self, symbol: str) -> Quote:
        assert self.http is not None
        data = self.http.get_json(f"/v2/stocks/{symbol}/quotes/latest", {"feed": self.feed})
        q = data["quote"]
        return Quote(
            symbol=symbol,
            ts=parse_rfc3339(q["t"]),
            provider=self.name,
            feed_type=self.live_feed_type(),
            received_at=self.clock.now(),
            bid=to_float(q.get("bp")),
            ask=to_float(q.get("ap")),
            bid_size=to_float(q.get("bs")),
            ask_size=to_float(q.get("as")),
        )

    def get_news(
        self, symbols: Sequence[str], start: datetime, end: datetime, limit: int = 1000
    ) -> list[NewsItem]:
        assert self.http is not None
        items: list[NewsItem] = []
        token: str | None = None
        while len(items) < limit:
            params: dict[str, Any] = {
                "symbols": ",".join(symbols),
                "start": _iso(start),
                "end": _iso(end),
                "limit": 50,
                "sort": "asc",
                "include_content": "false",
            }
            if token:
                params["page_token"] = token
            data = self.http.get_json("/v1beta1/news", params)
            for n in data.get("news") or []:
                items.append(
                    NewsItem(
                        provider=self.name,
                        provider_id=str(n["id"]),
                        headline=str(n.get("headline") or "").strip(),
                        published_at=parse_rfc3339(n["created_at"]),
                        symbols=tuple(s.upper() for s in n.get("symbols") or []),
                        summary=n.get("summary") or None,
                        url=n.get("url") or None,
                        source=n.get("source") or None,
                        author=n.get("author") or None,
                    )
                )
            token = data.get("next_page_token")
            if not token:
                break
        return items[:limit]
