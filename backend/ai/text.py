"""News and filing sentiment, and corporate event detection, against the database.

* ``score_articles`` stores the local (lexicon) score of every unscored article.
* ``score_filings`` downloads the primary document of recent filings of the
  configured forms (8-K by default) from EDGAR, size-capped, scores its text and
  stores only the score and the matched words (never the document).
* ``symbol_sentiment`` aggregates what was available at ``as_of``: news scores
  (local and, where given, the provider's), recent scored filings and detected
  events.
* ``detect_events`` runs the rule-based detectors over news, earnings records
  and filings and stores what they find (idempotent).

Outputs are descriptive inputs for research and strategy filters; nothing here
places, sizes or approves an order.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from backend.ai.events import (
    DETECTOR_VERSION,
    Event,
    earnings_event,
    filing_events,
    news_events,
)
from backend.ai.sentiment import (
    LEXICON,
    LEXICON_METHOD,
    LEXICON_VERSION,
    ScoredItem,
    aggregate,
    article_text,
    combined_score,
    provider_score,
)
from backend.core.clock import Clock
from backend.core.config import LoadedTradingConfig, normalize_symbol
from backend.core.errors import ConfigurationError, ProviderError
from backend.core.logging import get_logger, redact
from backend.core.provenance import json_safe
from backend.data.providers.sec_edgar import USER_AGENT_HELP, SecEdgarClient, document_path
from backend.database.models import DetectedEvent
from backend.database.repositories.system import AuditRepository
from backend.database.repositories.text import (
    ArticleSentimentRepository,
    DetectedEventRepository,
    NewsQueryRepository,
    SecFilingRepository,
)
from backend.database.session import Database

log = get_logger(__name__)

LEXICON_NOTE = (
    "Local sentiment is a finance word list with negation handling, not a language model: "
    "it misses context and sarcasm. Scores are descriptive, not forecasts."
)
EVENT_SOURCES = ("news", "earnings", "sec_filing")


def event_dict(e: DetectedEvent) -> dict[str, Any]:
    return {
        "id": e.id,
        "symbol": e.symbol,
        "event_type": e.event_type,
        "direction": e.direction,
        "source": e.source,
        "source_ref": e.source_ref,
        "title": e.title,
        "occurred_at": e.occurred_at,
        "available_at": e.available_at,
        "confidence": e.confidence,
        "detector_version": e.detector_version,
        "details": e.details,
    }


class TextAnalysisService:
    def __init__(
        self,
        db: Database,
        trading: LoadedTradingConfig,
        clock: Clock,
        edgar: Callable[[], SecEdgarClient] | None = None,
    ):
        self.db = db
        self.config = trading.config.ai
        self.clock = clock
        self.edgar = edgar

    # -- scoring ---------------------------------------------------------------------

    def score_articles(self, *, limit: int = 5000, actor: str = "system") -> dict[str, Any]:
        """Store lexicon scores for up to ``limit`` articles that have none."""
        now = self.clock.now()
        with self.db.session() as s:
            repo = ArticleSentimentRepository(s)
            articles = repo.unscored(LEXICON_METHOD, LEXICON_VERSION, limit)
            rows = []
            labels: Counter[str] = Counter()
            for a in articles:
                score = LEXICON.score(article_text(a.headline, a.summary))
                labels[score.label] += 1
                rows.append(
                    {
                        "article_id": a.id,
                        "method": LEXICON_METHOD,
                        "version": LEXICON_VERSION,
                        "score": score.score,
                        "label": score.label,
                        "positive": score.positive,
                        "negative": score.negative,
                        "details": {"matched": list(score.matched[:50])},
                        "computed_at": now,
                    }
                )
            stored = repo.add_many(rows)
            out = {"scored": stored, "labels": dict(labels), "method": LEXICON_VERSION}
            AuditRepository(s).record(actor, "ai.articles_scored", now, details=out)
        return out

    def score_filings(self, *, limit: int = 50, actor: str = "system") -> dict[str, Any]:
        """Download and score the primary documents of unscored filings (newest first)."""
        if self.edgar is None:
            raise ConfigurationError(USER_AGENT_HELP)
        cfg = self.config.sec_edgar
        with self.db.session() as s:
            pending = [
                (f.id, f.cik, f.accession_number, f.primary_document)
                for f in SecFilingRepository(s).without_sentiment(cfg.document_forms, limit)
            ]
        scored, failed = 0, []
        client = self.edgar()
        try:
            for filing_id, cik, accession, primary in pending:
                path = document_path(cik, accession, primary)
                if path is None:
                    continue
                try:
                    text, truncated = client.document_text(path, cfg.max_document_bytes)
                except (ProviderError, ValueError) as exc:
                    failed.append({"accession_number": accession, "error": redact(str(exc))})
                    continue
                score = LEXICON.score(text)
                now = self.clock.now()
                with self.db.session() as s:
                    filing = SecFilingRepository(s).get(filing_id)
                    filing.sentiment = {
                        **score.as_dict(),
                        "matched": list(score.matched[:50]),
                        "characters_scored": len(text),
                        "truncated": truncated,
                        "scored_at": now.isoformat(),
                    }
                    filing.updated_at = now
                scored += 1
        finally:
            client.close()
        out = {"scored": scored, "failed": failed, "pending": len(pending)}
        with self.db.session() as s:
            AuditRepository(s).record(actor, "ai.filings_scored", self.clock.now(), details=out)
        return out

    # -- aggregation -----------------------------------------------------------------

    def symbol_sentiment(
        self,
        symbol: str,
        *,
        as_of: datetime | None = None,
        lookback_hours: int | None = None,
        articles_limit: int = 20,
    ) -> dict[str, Any]:
        symbol = normalize_symbol(symbol)
        as_of = as_of or self.clock.now()
        if as_of.tzinfo is None:
            raise ValueError("as_of must be timezone-aware")
        hours = lookback_hours or self.config.sentiment.lookback_hours
        half_life = self.config.sentiment.half_life_hours
        start = as_of - timedelta(hours=hours)
        with self.db.session() as s:
            rows = NewsQueryRepository(s).for_symbols([symbol], start, as_of)
            stored = ArticleSentimentRepository(s).for_articles(
                [r.article_id for r in rows], LEXICON_METHOD, LEXICON_VERSION
            )
            filings = SecFilingRepository(s).list(symbol=symbol, as_of=as_of, limit=5)
            events = DetectedEventRepository(s).list(
                symbol=symbol, start=start, as_of=as_of, limit=50
            )
            filings_out = [
                {
                    "accession_number": f.accession_number,
                    "form": f.form,
                    "items": f.items,
                    "available_at": f.available_at,
                    "description": f.description,
                    "sentiment": f.sentiment,
                }
                for f, _ in filings
            ]
            events_out = [event_dict(e) for e in events]
        items, articles = [], []
        for r in rows:
            if r.article_id in stored:
                local = stored[r.article_id].score
                matched = stored[r.article_id].details.get("matched", [])
            else:
                score = LEXICON.score(article_text(r.headline, r.summary))
                local, matched = score.score, list(score.matched)
            prov = provider_score(symbol, r.provider_sentiment)
            combined = combined_score(local, prov)
            items.append(
                ScoredItem(r.available_at, combined, local, prov, str(r.article_id), r.headline)
            )
            articles.append(
                {
                    "id": r.article_id,
                    "headline": r.headline,
                    "provider": r.provider,
                    "published_at": r.published_at,
                    "available_at": r.available_at,
                    "local_score": local,
                    "provider_score": prov,
                    "combined_score": combined,
                    "matched": matched,
                }
            )
        news = aggregate(items, as_of, lookback_hours=hours, half_life_hours=half_life)
        return json_safe(
            {
                "symbol": symbol,
                "as_of": as_of,
                "lookback_hours": hours,
                "half_life_hours": half_life,
                "news": {
                    **news,
                    "method": f"{LEXICON_VERSION} (local) averaged with provider sentiment "
                    "where the provider gives one",
                },
                "articles": articles[::-1][:articles_limit],
                "filings": filings_out,
                "events": events_out,
                "note": LEXICON_NOTE,
            }
        )

    # -- events ----------------------------------------------------------------------

    def detect_events(
        self, *, since: datetime | None = None, actor: str = "system"
    ) -> dict[str, Any]:
        """Run every detector over sources available in ``(since, now]`` and store new
        events. Re-running is harmless (events are unique per source and detector)."""
        now = self.clock.now()
        found: list[Event] = []
        with self.db.session() as s:
            news = NewsQueryRepository(s)
            for a in news.available_between(since, now):
                found += news_events(
                    article_id=a.id,
                    symbols=sorted(set(a.symbols or [])),
                    headline=a.headline,
                    published_at=a.published_at,
                    available_at=a.available_at,
                )
            for e, symbol in news.earnings_with_symbols(since.date() if since else None):
                event = earnings_event(
                    record_id=e.id,
                    symbol=symbol,
                    report_date=e.report_date,
                    time_of_day=e.time_of_day,
                    eps_estimate=e.eps_estimate,
                    eps_actual=e.eps_actual,
                    fiscal_year=e.fiscal_year,
                    fiscal_quarter=e.fiscal_quarter,
                )
                # An actual reported "in the future" of now is not knowable yet.
                if event is not None and event.available_at <= now:
                    found.append(event)
            for f, symbol in SecFilingRepository(s).since(since, now):
                found += filing_events(
                    filing_id=f.id,
                    symbol=symbol,
                    form=f.form,
                    items=list(f.items or []),
                    accession_number=f.accession_number,
                    accepted_at=f.accepted_at,
                    available_at=f.available_at,
                    description=f.description,
                )
            inserted = DetectedEventRepository(s).add_many(
                [json_safe_row(e.row(now)) for e in found]
            )
            out = {
                "found": len(found),
                "inserted": inserted,
                "by_type": dict(Counter(e.event_type for e in found)),
                "by_source": dict(Counter(e.source for e in found)),
                "detector_version": DETECTOR_VERSION,
                "since": since.isoformat() if since else None,
            }
            AuditRepository(s).record(actor, "ai.events_detected", now, details=out)
        return out

    def list_events(
        self,
        *,
        symbol: str | None = None,
        event_type: str | None = None,
        source: str | None = None,
        start: datetime | None = None,
        as_of: datetime | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        if source is not None and source not in EVENT_SOURCES:
            raise ValueError(f"source must be one of {', '.join(EVENT_SOURCES)}")
        with self.db.session() as s:
            return [
                event_dict(e)
                for e in DetectedEventRepository(s).list(
                    symbol=normalize_symbol(symbol) if symbol else None,
                    event_type=event_type,
                    source=source,
                    start=start,
                    as_of=as_of,
                    limit=limit,
                    offset=offset,
                )
            ]

    def list_filings(
        self,
        *,
        symbol: str | None = None,
        form: str | None = None,
        as_of: datetime | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        with self.db.session() as s:
            return [
                {
                    "id": f.id,
                    "symbol": sym,
                    "cik": f.cik,
                    "accession_number": f.accession_number,
                    "form": f.form,
                    "items": f.items,
                    "filing_date": f.filing_date,
                    "report_date": f.report_date,
                    "accepted_at": f.accepted_at,
                    "available_at": f.available_at,
                    "primary_document": f.primary_document,
                    "document_url": f.document_url,
                    "description": f.description,
                    "sentiment": f.sentiment,
                }
                for f, sym in SecFilingRepository(s).list(
                    symbol=normalize_symbol(symbol) if symbol else None,
                    form=form,
                    as_of=as_of,
                    limit=limit,
                    offset=offset,
                )
            ]


def json_safe_row(row: dict[str, Any]) -> dict[str, Any]:
    """JSON-safe ``details`` (datetimes stay datetimes for their columns)."""
    return {**row, "details": json_safe(row["details"])}
