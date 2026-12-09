"""Network-free historical feeds; stored availability and completed candles are causal."""

from __future__ import annotations

from dataclasses import asdict
from datetime import date

from sqlalchemy import select

from backend.core.calendar import TradingCalendar
from backend.core.clock import Clock
from backend.core.enums import Adjustment, Capability, EarningsTime, Timeframe
from backend.core.errors import ProviderError
from backend.core.provenance import document_fingerprint
from backend.data.models import Bar, EarningsRecord, InstrumentInfo, NewsItem, UniverseAsset
from backend.data.providers.base import MarketDataProvider
from backend.database.models import EarningsEvent, Instrument, NewsArticle, PriceBar
from backend.database.session import Database


class ReplayData(MarketDataProvider):
    name = "replay"
    capabilities = frozenset(
        (
            Capability.BARS,
            Capability.NEWS,
            Capability.EARNINGS,
            Capability.INSTRUMENTS,
        )
    )

    def __init__(
        self,
        source: Database,
        clock: Clock,
        calendar: TradingCalendar,
        adjustment: Adjustment,
        through: date,
    ):
        super().__init__(clock=clock, calendar=calendar, latency="historical")
        self.bars: dict[str, list[Bar]] = {}
        self.instruments: dict[str, InstrumentInfo] = {}
        with source.session() as s:
            instruments = list(s.scalars(select(Instrument).order_by(Instrument.symbol)))
            names = {row.id: row.symbol for row in instruments}
            for row in instruments:
                self.instruments[row.symbol] = InstrumentInfo(
                    symbol=row.symbol,
                    provider=self.name,
                    name=row.name,
                    exchange=row.exchange,
                    asset_class=row.asset_class,
                    instrument_type=row.instrument_type,
                    sector=row.sector,
                    industry=row.industry,
                    currency=row.currency,
                    is_active=row.is_active,
                    listed_date=row.listed_date,
                    delisted_date=row.delisted_date,
                )
            for row in s.scalars(
                select(PriceBar)
                .where(
                    PriceBar.timeframe == Timeframe.DAY_1.value,
                    PriceBar.adjustment == adjustment.value,
                    PriceBar.ts <= calendar.session(through).close,
                )
                .order_by(PriceBar.instrument_id, PriceBar.ts)
            ):
                symbol = names[row.instrument_id]
                self.bars.setdefault(symbol, []).append(
                    Bar(
                        symbol=symbol,
                        timeframe=Timeframe.DAY_1,
                        ts=row.ts,
                        open=float(row.open),
                        high=float(row.high),
                        low=float(row.low),
                        close=float(row.close),
                        volume=float(row.volume),
                        provider=row.provider,
                        adjustment=adjustment,
                        available_at=row.available_at,
                        vwap=float(row.vwap) if row.vwap is not None else None,
                        trade_count=row.trade_count,
                    )
                )
            self.news = [
                (
                    max(row.available_at, row.published_at),
                    NewsItem(
                        provider=row.provider,
                        provider_id=row.provider_id,
                        headline=row.headline,
                        published_at=row.published_at,
                        symbols=tuple(row.symbols),
                        summary=row.summary,
                        url=row.url,
                        source=row.source,
                        author=row.author,
                        provider_sentiment=row.provider_sentiment,
                        available_at=max(row.available_at, row.published_at),
                    ),
                )
                for row in s.scalars(select(NewsArticle).order_by(NewsArticle.id))
            ]
            self.earnings = [
                (
                    max(row.ingested_at, row.updated_at),
                    EarningsRecord(
                        symbol=names[row.instrument_id],
                        provider=row.provider,
                        report_date=row.report_date,
                        time_of_day=EarningsTime(row.time_of_day),
                        fiscal_year=row.fiscal_year,
                        fiscal_quarter=row.fiscal_quarter,
                        fiscal_period_end=row.fiscal_period_end,
                        eps_estimate=row.eps_estimate,
                        eps_actual=row.eps_actual,
                        revenue_estimate=row.revenue_estimate,
                        revenue_actual=row.revenue_actual,
                    ),
                )
                for row in s.scalars(select(EarningsEvent).order_by(EarningsEvent.id))
            ]
        if not self.bars:
            raise ProviderError(self.name, "No stored adjusted daily bars cover this replay.")
        payload = {
            "instruments": [asdict(i) for i in self.instruments.values()],
            "bars": {name: [asdict(b) for b in bars] for name, bars in sorted(self.bars.items())},
            "news": [(at, asdict(item)) for at, item in self.news],
            "earnings": [(at, asdict(item)) for at, item in self.earnings],
        }
        self.sha256 = document_fingerprint(payload)

    def _available(self, bar: Bar) -> bool:
        return self.calendar.bar_available_at(bar.ts, bar.timeframe) <= self.clock.now() and (
            bar.available_at is None or bar.available_at <= self.clock.now()
        )

    def get_bars(self, symbol, timeframe, start, end, adjustment):
        if timeframe is not Timeframe.DAY_1:
            raise self._unsupported("intraday replay")
        return [
            bar
            for bar in self.bars.get(symbol, [])
            if bar.adjustment is adjustment and start <= bar.ts <= end and self._available(bar)
        ]

    def price(self, symbol: str) -> float | None:
        return next(
            (bar.close for bar in reversed(self.bars.get(symbol, [])) if self._available(bar)),
            None,
        )

    def get_news(self, symbols, start, end, limit=1000):
        selected = set(symbols)
        return [
            item
            for at, item in self.news
            if at <= self.clock.now()
            and start <= item.published_at <= end
            and selected.intersection(item.symbols)
        ][:limit]

    def get_earnings(self, symbols, start, end):
        selected = set(symbols)
        return [
            item
            for at, item in self.earnings
            if at <= self.clock.now()
            and item.symbol in selected
            and start <= item.report_date <= end
        ]

    def get_instrument(self, symbol):
        if symbol not in self.instruments:
            raise ProviderError(self.name, f"No stored instrument metadata for {symbol}.")
        return self.instruments[symbol]

    def list_assets(self):
        day = self.calendar.local_date(self.clock.now())
        return [
            UniverseAsset(info, tradable=True, halted=False)
            for symbol, info in self.instruments.items()
            if self.price(symbol) is not None
            and info.is_active
            and (info.listed_date is None or info.listed_date <= day)
            and (info.delisted_date is None or info.delisted_date > day)
        ]
