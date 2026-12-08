"""Repositories for market data tables. All reads that feed decisions accept ``as_of``
and only return rows whose ``available_at <= as_of`` (no look-ahead)."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from datetime import date, datetime

import pandas as pd
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from backend.core.enums import Adjustment, Timeframe
from backend.data.models import (
    Bar,
    EarningsRecord,
    EconomicObservationRecord,
    FinancialStatementRecord,
    InstrumentInfo,
    NewsItem,
)
from backend.database.models import (
    EarningsEvent,
    EconomicObservation,
    FinancialStatement,
    Instrument,
    NewsArticle,
    NewsArticleSymbol,
    PriceBar,
    UniverseMembership,
)
from backend.database.repositories.upsert import ConflictPolicy, bulk_upsert


class InstrumentRepository:
    def __init__(self, session: Session):
        self.s = session

    def get(self, symbol: str) -> Instrument | None:
        return self.s.scalar(select(Instrument).where(Instrument.symbol == symbol))

    def get_or_create(self, symbol: str, now: datetime, source: str = "auto") -> Instrument:
        inst = self.get(symbol)
        if inst is not None:
            return inst
        rows = [
            {
                "symbol": symbol,
                "source": source,
                "asset_class": "us_equity",
                "currency": "USD",
                "is_active": True,
                "created_at": now,
                "updated_at": now,
            }
        ]
        bulk_upsert(self.s, Instrument.__table__, rows, ["symbol"], returning="id")
        inst = self.get(symbol)
        assert inst is not None
        return inst

    def ids_for(self, symbols: Iterable[str], now: datetime) -> dict[str, int]:
        return {sym: self.get_or_create(sym, now).id for sym in symbols}

    def upsert_info(self, info: InstrumentInfo, now: datetime) -> Instrument:
        inst = self.get_or_create(info.symbol, now, source=info.provider)
        for attr in (
            "name",
            "exchange",
            "asset_class",
            "instrument_type",
            "sector",
            "industry",
            "currency",
            "is_active",
            "listed_date",
            "delisted_date",
        ):
            value = getattr(info, attr)
            if value is not None:
                setattr(inst, attr, value)
        inst.source = info.provider
        inst.updated_at = now
        self.s.flush()
        return inst

    def list(
        self, active_only: bool = False, limit: int = 1000, offset: int = 0
    ) -> list[Instrument]:
        q = select(Instrument).order_by(Instrument.symbol).limit(limit).offset(offset)
        if active_only:
            q = q.where(Instrument.is_active.is_(True))
        return list(self.s.scalars(q))

    def add_membership(
        self, universe: str, symbol: str, start: date, end: date | None, source: str, now: datetime
    ) -> None:
        inst = self.get_or_create(symbol, now)
        rows = [
            {
                "universe": universe,
                "instrument_id": inst.id,
                "start_date": start,
                "end_date": end,
                "source": source,
            }
        ]
        bulk_upsert(
            self.s,
            UniverseMembership.__table__,
            rows,
            ["universe", "instrument_id", "start_date"],
            policy="update",
            update_columns=["end_date", "source"],
        )

    def universe_as_of(self, universe: str, on: date) -> list[str]:
        """Symbols that were members of ``universe`` on date ``on`` (survivorship-safe)."""
        q = (
            select(Instrument.symbol)
            .join(UniverseMembership, UniverseMembership.instrument_id == Instrument.id)
            .where(
                UniverseMembership.universe == universe,
                UniverseMembership.start_date <= on,
                (UniverseMembership.end_date.is_(None)) | (UniverseMembership.end_date >= on),
            )
            .order_by(Instrument.symbol)
        )
        return list(self.s.scalars(q))


class BarRepository:
    def __init__(self, session: Session):
        self.s = session

    def upsert(
        self,
        instrument_id: int,
        bars: Sequence[Bar],
        available_at: Sequence[datetime],
        ingested_at: datetime,
        policy: ConflictPolicy = "ignore",
    ) -> int:
        rows = [
            {
                "instrument_id": instrument_id,
                "timeframe": b.timeframe.value,
                "adjustment": b.adjustment.value,
                "ts": b.ts,
                "open": b.open,
                "high": b.high,
                "low": b.low,
                "close": b.close,
                "volume": b.volume,
                "vwap": b.vwap,
                "trade_count": b.trade_count,
                "provider": b.provider,
                "feed_type": b.feed_type.value,
                "available_at": avail,
                "ingested_at": ingested_at,
            }
            for b, avail in zip(bars, available_at, strict=True)
        ]
        return bulk_upsert(
            self.s,
            PriceBar.__table__,
            rows,
            ["instrument_id", "timeframe", "adjustment", "ts"],
            policy=policy,
            returning="ts",
        )

    def latest_ts(
        self, instrument_id: int, timeframe: Timeframe, adjustment: Adjustment
    ) -> datetime | None:
        return self.s.scalar(
            select(func.max(PriceBar.ts)).where(
                PriceBar.instrument_id == instrument_id,
                PriceBar.timeframe == timeframe.value,
                PriceBar.adjustment == adjustment.value,
            )
        )

    def get(
        self,
        instrument_id: int,
        timeframe: Timeframe,
        adjustment: Adjustment,
        start: datetime | None = None,
        end: datetime | None = None,
        as_of: datetime | None = None,
        limit: int | None = None,
    ) -> list[PriceBar]:
        q = select(PriceBar).where(
            PriceBar.instrument_id == instrument_id,
            PriceBar.timeframe == timeframe.value,
            PriceBar.adjustment == adjustment.value,
        )
        if start is not None:
            q = q.where(PriceBar.ts >= start)
        if end is not None:
            q = q.where(PriceBar.ts <= end)
        if as_of is not None:
            q = q.where(PriceBar.available_at <= as_of)
        if limit is not None:
            # most recent `limit` bars, returned in ascending order
            inner = q.order_by(PriceBar.ts.desc()).limit(limit).subquery()
            q = select(PriceBar).join(
                inner,
                (PriceBar.instrument_id == inner.c.instrument_id)
                & (PriceBar.timeframe == inner.c.timeframe)
                & (PriceBar.adjustment == inner.c.adjustment)
                & (PriceBar.ts == inner.c.ts),
            )
        return list(self.s.scalars(q.order_by(PriceBar.ts)))

    def get_frame(self, *args, **kwargs) -> pd.DataFrame:
        rows = self.get(*args, **kwargs)
        columns = ["open", "high", "low", "close", "volume", "vwap", "trade_count", "available_at"]
        if not rows:
            return pd.DataFrame(columns=columns, index=pd.DatetimeIndex([], tz="UTC", name="ts"))
        frame = pd.DataFrame(
            {c: [getattr(r, c) for r in rows] for c in columns},
            index=pd.DatetimeIndex([r.ts for r in rows], name="ts"),
        )
        return frame

    def provider_counts(
        self,
        instrument_id: int,
        timeframe: Timeframe,
        adjustment: Adjustment,
        start: datetime | None = None,
        as_of: datetime | None = None,
    ) -> dict[str, int]:
        """Number of bars per provider (data provenance for backtest reports)."""
        q = select(PriceBar.provider, func.count()).where(
            PriceBar.instrument_id == instrument_id,
            PriceBar.timeframe == timeframe.value,
            PriceBar.adjustment == adjustment.value,
        )
        if start is not None:
            q = q.where(PriceBar.ts >= start)
        if as_of is not None:
            q = q.where(PriceBar.available_at <= as_of)
        return {provider: int(n) for provider, n in self.s.execute(q.group_by(PriceBar.provider))}

    def timestamps(
        self,
        instrument_id: int,
        timeframe: Timeframe,
        adjustment: Adjustment,
        start: datetime,
        end: datetime,
    ) -> list[datetime]:
        return list(
            self.s.scalars(
                select(PriceBar.ts)
                .where(
                    PriceBar.instrument_id == instrument_id,
                    PriceBar.timeframe == timeframe.value,
                    PriceBar.adjustment == adjustment.value,
                    PriceBar.ts >= start,
                    PriceBar.ts <= end,
                )
                .order_by(PriceBar.ts)
            )
        )

    def get_at(
        self, instrument_id: int, timeframe: Timeframe, adjustment: Adjustment, ts: datetime
    ) -> PriceBar | None:
        return self.s.get(PriceBar, (instrument_id, timeframe.value, adjustment.value, ts))

    def coverage(self) -> list[dict]:
        q = (
            select(
                Instrument.symbol,
                PriceBar.timeframe,
                PriceBar.adjustment,
                func.count().label("bars"),
                func.min(PriceBar.ts).label("first_ts"),
                func.max(PriceBar.ts).label("last_ts"),
            )
            .join(Instrument, Instrument.id == PriceBar.instrument_id)
            .group_by(Instrument.symbol, PriceBar.timeframe, PriceBar.adjustment)
            .order_by(Instrument.symbol)
        )
        return [dict(r._mapping) for r in self.s.execute(q)]


class NewsRepository:
    def __init__(self, session: Session):
        self.s = session

    def upsert(self, items: Sequence[NewsItem], now: datetime) -> int:
        inserted = 0
        for item in items:
            exists = self.s.scalar(
                select(NewsArticle.id).where(
                    NewsArticle.provider == item.provider,
                    NewsArticle.provider_id == item.provider_id,
                )
            )
            if exists is not None:
                continue
            # A story is never treated as available before it was ingested if the
            # provider reports a publication time in the future.
            available_at = item.published_at if item.published_at <= now else now
            if item.available_at is not None:
                available_at = max(available_at, item.available_at)
            article = NewsArticle(
                provider=item.provider,
                provider_id=item.provider_id,
                headline=item.headline,
                summary=item.summary,
                url=item.url,
                source=item.source,
                author=item.author,
                symbols=list(item.symbols),
                published_at=item.published_at,
                available_at=available_at,
                provider_sentiment=item.provider_sentiment,
                ingested_at=now,
            )
            article.symbol_links = [NewsArticleSymbol(symbol=s) for s in sorted(set(item.symbols))]
            self.s.add(article)
            inserted += 1
        self.s.flush()
        return inserted

    def list(
        self,
        symbol: str | None = None,
        start: datetime | None = None,
        end: datetime | None = None,
        as_of: datetime | None = None,
        limit: int = 100,
    ) -> list[NewsArticle]:
        q = select(NewsArticle)
        if symbol:
            q = q.join(NewsArticleSymbol).where(NewsArticleSymbol.symbol == symbol)
        if start:
            q = q.where(NewsArticle.published_at >= start)
        if end:
            q = q.where(NewsArticle.published_at <= end)
        if as_of:
            q = q.where(NewsArticle.available_at <= as_of)
        return list(self.s.scalars(q.order_by(NewsArticle.published_at.desc()).limit(limit)))


class EarningsRepository:
    def __init__(self, session: Session):
        self.s = session

    def upsert(self, records: Sequence[EarningsRecord], ids: dict[str, int], now: datetime) -> int:
        rows = [
            {
                "instrument_id": ids[r.symbol],
                "provider": r.provider,
                "report_date": r.report_date,
                "time_of_day": r.time_of_day.value,
                "fiscal_year": r.fiscal_year,
                "fiscal_quarter": r.fiscal_quarter,
                "fiscal_period_end": r.fiscal_period_end,
                "eps_estimate": r.eps_estimate,
                "eps_actual": r.eps_actual,
                "revenue_estimate": r.revenue_estimate,
                "revenue_actual": r.revenue_actual,
                "ingested_at": now,
                "updated_at": now,
            }
            for r in records
        ]
        # Estimates become actuals after the report, so later values overwrite earlier ones.
        return bulk_upsert(
            self.s,
            EarningsEvent.__table__,
            rows,
            ["instrument_id", "provider", "report_date"],
            policy="update",
            update_columns=[
                "time_of_day",
                "fiscal_year",
                "fiscal_quarter",
                "fiscal_period_end",
                "eps_estimate",
                "eps_actual",
                "revenue_estimate",
                "revenue_actual",
                "updated_at",
            ],
            returning="id",
        )

    def list(
        self, instrument_id: int | None = None, start: date | None = None, end: date | None = None
    ) -> list[EarningsEvent]:
        q = select(EarningsEvent)
        if instrument_id is not None:
            q = q.where(EarningsEvent.instrument_id == instrument_id)
        if start:
            q = q.where(EarningsEvent.report_date >= start)
        if end:
            q = q.where(EarningsEvent.report_date <= end)
        return list(self.s.scalars(q.order_by(EarningsEvent.report_date)))


class FinancialsRepository:
    def __init__(self, session: Session):
        self.s = session

    def upsert(
        self, records: Sequence[FinancialStatementRecord], ids: dict[str, int], now: datetime
    ) -> int:
        rows = [
            {
                "instrument_id": ids[r.symbol],
                "provider": r.provider,
                "statement_type": r.statement_type.value,
                "fiscal_period": r.fiscal_period,
                "fiscal_year": r.fiscal_year,
                "period_start": r.period_start,
                "period_end": r.period_end,
                "filed_date": r.filed_date,
                "available_at": r.available_at,
                "available_at_estimated": r.available_at_estimated,
                "currency": r.currency,
                "line_items": r.line_items,
                "ingested_at": now,
            }
            for r in records
        ]
        # First-seen wins: keeps the originally reported figures (closer to point-in-time).
        return bulk_upsert(
            self.s,
            FinancialStatement.__table__,
            rows,
            ["instrument_id", "provider", "statement_type", "period_end", "fiscal_period"],
            returning="id",
        )

    def list(self, instrument_id: int, as_of: datetime | None = None) -> list[FinancialStatement]:
        q = select(FinancialStatement).where(FinancialStatement.instrument_id == instrument_id)
        if as_of:
            q = q.where(FinancialStatement.available_at <= as_of)
        return list(self.s.scalars(q.order_by(FinancialStatement.period_end)))


class EconomicRepository:
    def __init__(self, session: Session):
        self.s = session

    def upsert(self, records: Sequence[EconomicObservationRecord], now: datetime) -> int:
        rows = [
            {
                "series_id": r.series_id,
                "observation_date": r.observation_date,
                "value": r.value,
                "unit": r.unit,
                "provider": r.provider,
                "available_at": r.available_at,
                "available_at_estimated": r.available_at_estimated,
                "ingested_at": now,
            }
            for r in records
        ]
        # First-seen wins: later revisions do not overwrite what was known at the time.
        return bulk_upsert(
            self.s,
            EconomicObservation.__table__,
            rows,
            ["series_id", "observation_date", "provider"],
            returning="id",
        )

    def list(self, series_id: str, as_of: datetime | None = None) -> list[EconomicObservation]:
        q = select(EconomicObservation).where(EconomicObservation.series_id == series_id)
        if as_of:
            q = q.where(EconomicObservation.available_at <= as_of)
        return list(self.s.scalars(q.order_by(EconomicObservation.observation_date)))
