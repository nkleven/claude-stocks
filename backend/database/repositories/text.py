"""News sentiment, SEC filings and detected events."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.database.models import (
    ArticleSentiment,
    DetectedEvent,
    EarningsEvent,
    Instrument,
    NewsArticle,
    NewsArticleSymbol,
    SecFiling,
)
from backend.database.repositories.upsert import bulk_upsert


@dataclass(frozen=True)
class ArticleRow:
    article_id: int
    symbol: str
    headline: str
    summary: str | None
    provider: str
    provider_sentiment: dict[str, Any] | None
    published_at: datetime
    available_at: datetime


class NewsQueryRepository:
    def __init__(self, session: Session):
        self.s = session

    def for_symbols(
        self,
        symbols: Sequence[str],
        start: datetime | None,
        as_of: datetime,
        limit: int | None = None,
    ) -> list[ArticleRow]:
        """Articles linked to ``symbols`` that were available in ``(start, as_of]``,
        one row per (article, symbol), oldest first (newest ``limit`` if given)."""
        if not symbols:
            return []
        q = (
            select(NewsArticle, NewsArticleSymbol.symbol)
            .join(NewsArticleSymbol)
            .where(NewsArticleSymbol.symbol.in_(list(symbols)), NewsArticle.available_at <= as_of)
        )
        if start is not None:
            q = q.where(NewsArticle.available_at > start)
        if limit is not None:
            q = q.order_by(NewsArticle.available_at.desc(), NewsArticle.id.desc()).limit(limit)
        else:
            q = q.order_by(NewsArticle.available_at, NewsArticle.id)
        rows = [
            ArticleRow(
                a.id,
                symbol,
                a.headline,
                a.summary,
                a.provider,
                a.provider_sentiment,
                a.published_at,
                a.available_at,
            )
            for a, symbol in self.s.execute(q)
        ]
        return rows[::-1] if limit is not None else rows

    def available_between(self, start: datetime | None, as_of: datetime) -> list[NewsArticle]:
        q = select(NewsArticle).where(NewsArticle.available_at <= as_of)
        if start is not None:
            q = q.where(NewsArticle.available_at > start)
        return list(self.s.scalars(q.order_by(NewsArticle.available_at, NewsArticle.id)))

    def earnings_with_symbols(self, since: date | None) -> list[tuple[EarningsEvent, str]]:
        q = select(EarningsEvent, Instrument.symbol).join(
            Instrument, Instrument.id == EarningsEvent.instrument_id
        )
        if since is not None:
            q = q.where(EarningsEvent.report_date >= since)
        return [(e, sym) for e, sym in self.s.execute(q.order_by(EarningsEvent.report_date))]


class ArticleSentimentRepository:
    def __init__(self, session: Session):
        self.s = session

    def unscored(self, method: str, version: str, limit: int) -> list[NewsArticle]:
        scored = select(ArticleSentiment.article_id).where(
            ArticleSentiment.method == method, ArticleSentiment.version == version
        )
        q = (
            select(NewsArticle)
            .where(NewsArticle.id.not_in(scored))
            .order_by(NewsArticle.id)
            .limit(limit)
        )
        return list(self.s.scalars(q))

    def add_many(self, rows: Sequence[dict[str, Any]]) -> int:
        return bulk_upsert(
            self.s,
            ArticleSentiment.__table__,
            list(rows),
            ["article_id", "method", "version"],
            policy="ignore",
            returning="id",
        )

    def for_articles(
        self, article_ids: Sequence[int], method: str, version: str
    ) -> dict[int, ArticleSentiment]:
        if not article_ids:
            return {}
        q = select(ArticleSentiment).where(
            ArticleSentiment.article_id.in_(list(article_ids)),
            ArticleSentiment.method == method,
            ArticleSentiment.version == version,
        )
        return {r.article_id: r for r in self.s.scalars(q)}


class SecFilingRepository:
    def __init__(self, session: Session):
        self.s = session

    def upsert(self, rows: Sequence[dict[str, Any]]) -> int:
        """Insert new filings; a known accession number is left as stored (filings
        are immutable once accepted; amendments have their own accession number)."""
        return bulk_upsert(
            self.s,
            SecFiling.__table__,
            list(rows),
            ["accession_number"],
            policy="ignore",
            returning="id",
        )

    def get(self, filing_id: int) -> SecFiling | None:
        return self.s.get(SecFiling, filing_id)

    def without_sentiment(self, forms: Sequence[str], limit: int) -> list[SecFiling]:
        q = (
            select(SecFiling)
            .where(
                SecFiling.form.in_(list(forms)),
                SecFiling.sentiment.is_(None),
                SecFiling.document_url.is_not(None),
            )
            .order_by(SecFiling.available_at.desc())
            .limit(limit)
        )
        return list(self.s.scalars(q))

    def list(
        self,
        *,
        symbol: str | None = None,
        form: str | None = None,
        start: datetime | None = None,
        as_of: datetime | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[tuple[SecFiling, str]]:
        q = select(SecFiling, Instrument.symbol).join(
            Instrument, Instrument.id == SecFiling.instrument_id
        )
        if symbol is not None:
            q = q.where(Instrument.symbol == symbol)
        if form is not None:
            q = q.where(SecFiling.form == form)
        if start is not None:
            q = q.where(SecFiling.available_at >= start)
        if as_of is not None:
            q = q.where(SecFiling.available_at <= as_of)
        q = q.order_by(SecFiling.available_at.desc(), SecFiling.id.desc()).limit(limit)
        return [(f, sym) for f, sym in self.s.execute(q.offset(offset))]

    def since(self, start: datetime | None, as_of: datetime) -> list[tuple[SecFiling, str]]:
        q = select(SecFiling, Instrument.symbol).join(
            Instrument, Instrument.id == SecFiling.instrument_id
        )
        if start is not None:
            q = q.where(SecFiling.available_at > start)
        q = q.where(SecFiling.available_at <= as_of).order_by(SecFiling.available_at)
        return [(f, sym) for f, sym in self.s.execute(q)]


class DetectedEventRepository:
    def __init__(self, session: Session):
        self.s = session

    def add_many(self, rows: Sequence[dict[str, Any]]) -> int:
        return bulk_upsert(
            self.s,
            DetectedEvent.__table__,
            list(rows),
            ["source", "source_ref", "symbol", "event_type", "detector_version"],
            policy="ignore",
            returning="id",
        )

    def list(
        self,
        *,
        symbol: str | None = None,
        event_type: str | None = None,
        source: str | None = None,
        start: datetime | None = None,
        as_of: datetime | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[DetectedEvent]:
        q = select(DetectedEvent)
        if symbol is not None:
            q = q.where(DetectedEvent.symbol == symbol)
        if event_type is not None:
            q = q.where(DetectedEvent.event_type == event_type)
        if source is not None:
            q = q.where(DetectedEvent.source == source)
        if start is not None:
            q = q.where(DetectedEvent.available_at >= start)
        if as_of is not None:
            q = q.where(DetectedEvent.available_at <= as_of)
        q = q.order_by(DetectedEvent.available_at.desc(), DetectedEvent.id.desc())
        return list(self.s.scalars(q.limit(limit).offset(offset)))
