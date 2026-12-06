"""Text analysis against the database: article scores, point-in-time symbol
sentiment, event detection, EDGAR filing ingestion (mocked HTTP) and a model
using sentiment features.

All news, earnings and filings here are invented test data; bars are SYNTHETIC.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import httpx
import pytest
import respx
from sqlalchemy import select

from backend.ai.text import TextAnalysisService
from backend.core.calendar import NY
from backend.core.clock import FixedClock
from backend.core.config import DEFAULT_TRADING_CONFIG, load_trading_config
from backend.core.enums import EarningsTime
from backend.core.errors import ConfigurationError
from backend.data.ingestion import IngestionService
from backend.data.models import EarningsRecord, NewsItem
from backend.data.providers.registry import ProviderRegistry
from backend.data.providers.sec_edgar import SecEdgarClient
from backend.database.models import ArticleSentiment, IngestionRun, SecFiling
from backend.database.repositories.market import (
    EarningsRepository,
    InstrumentRepository,
    NewsRepository,
)
from tests.fixtures import ar1_frame, start_for, store_frame
from tests.integration.test_ai_service import SYMBOLS, config, service, train

NOW = datetime(2024, 7, 10, 22, 0, tzinfo=UTC)
UA = "Test Operator ops@example.com"
SUBMISSIONS = {
    "cik": "123",
    "filings": {
        "recent": {
            "accessionNumber": ["0000000123-24-000002", "0000000123-24-000001"],
            "filingDate": ["2024-07-09", "2024-05-01"],
            "reportDate": ["2024-07-09", "2024-03-31"],
            "acceptanceDateTime": ["2024-07-09T16:05:00.000Z", "2024-05-01T08:00:00.000Z"],
            "form": ["8-K", "10-Q"],
            "items": ["2.02,1.03", ""],
            "primaryDocument": ["ex8k.htm", "q.htm"],
            "primaryDocDescription": ["8-K", "10-Q"],
        }
    },
}


@pytest.fixture
def loaded():
    return load_trading_config(DEFAULT_TRADING_CONFIG)


def edgar():
    return SecEdgarClient(UA, sleep=lambda s: None)


@pytest.fixture
def text(db, loaded):
    return TextAnalysisService(db, loaded, FixedClock(NOW), edgar)


def add_news(db, *items: NewsItem) -> None:
    with db.session() as s:
        NewsRepository(s).upsert(list(items), NOW)


def news(pid: str, headline: str, at: datetime, symbols=("ACME",), **kw) -> NewsItem:
    return NewsItem("fake", pid, headline, at, tuple(symbols), **kw)


def test_score_articles_once(db, text):
    add_news(
        db,
        news("1", "Acme beats estimates on strong growth", NOW - timedelta(hours=5)),
        news("2", "Acme warns of weak demand", NOW - timedelta(hours=4)),
        news("3", "Acme schedules a call", NOW - timedelta(hours=3)),
    )
    out = text.score_articles(actor="cli")
    assert out["scored"] == 3 and out["labels"] == {"positive": 1, "negative": 1, "neutral": 1}
    assert text.score_articles()["scored"] == 0
    with db.session() as s:
        rows = list(s.scalars(select(ArticleSentiment).order_by(ArticleSentiment.article_id)))
    assert [r.label for r in rows] == ["positive", "negative", "neutral"]
    assert rows[0].details["matched"] == ["beats", "strong", "growth"]


def test_symbol_sentiment_is_point_in_time(db, text):
    av = {"overall_score": 0.1, "tickers": [{"ticker": "ACME", "score": -0.6}]}
    add_news(
        db,
        news("old", "Acme record profit", NOW - timedelta(hours=100)),  # outside 72h
        news("a", "Acme beats estimates", NOW - timedelta(hours=24)),
        news("b", "Acme cuts outlook", NOW - timedelta(hours=1), provider_sentiment=av),
        news("other", "Other Co surges", NOW - timedelta(hours=1), symbols=("OTHR",)),
    )
    text.score_articles()
    out = text.symbol_sentiment("acme")
    assert out["symbol"] == "ACME" and out["news"]["count"] == 2
    assert [a["headline"] for a in out["articles"]] == ["Acme cuts outlook", "Acme beats estimates"]
    b = out["articles"][0]
    assert b["provider_score"] == -0.6
    assert b["combined_score"] == pytest.approx((b["local_score"] - 0.6) / 2)
    assert out["news"]["with_provider_score"] == 1 and out["news"]["label"] == "negative"
    assert "word list" in out["note"]
    # Before story b was available, only story a counts.
    earlier = text.symbol_sentiment("ACME", as_of=NOW - timedelta(hours=2))
    assert earlier["news"]["count"] == 1 and earlier["news"]["label"] == "positive"
    # Unscored articles are scored on the fly with the same lexicon.
    add_news(db, news("c", "Acme upgraded", NOW - timedelta(minutes=5)))
    assert text.symbol_sentiment("ACME")["news"]["count"] == 3
    with pytest.raises(ValueError, match="timezone-aware"):
        text.symbol_sentiment("ACME", as_of=datetime(2024, 7, 10))


def _ingestion(db, loaded, factory=edgar) -> IngestionService:
    from backend.core.calendar import TradingCalendar

    return IngestionService(
        db,
        ProviderRegistry({}, {}),
        loaded.config,
        FixedClock(NOW),
        TradingCalendar(),
        None,
        factory,
    )


def _mock_edgar():
    respx.get("https://www.sec.gov/files/company_tickers.json").mock(
        return_value=httpx.Response(200, json={"0": {"cik_str": 123, "ticker": "ACME"}})
    )
    respx.get("https://data.sec.gov/submissions/CIK0000000123.json").mock(
        return_value=httpx.Response(200, json=SUBMISSIONS)
    )


@respx.mock
def test_ingest_filings(db, loaded):
    _mock_edgar()
    ingestion = _ingestion(db, loaded)
    result = ingestion.ingest_filings(["ACME", "NOPE"], triggered_by="cli")
    assert result.rows_received == 2 and result.rows_inserted == 2
    assert result.status.value == "succeeded"
    assert [i["code"] for i in result.issues] == ["no_cik"]
    with db.session() as s:
        filings = list(s.scalars(select(SecFiling).order_by(SecFiling.accession_number)))
        run = s.scalar(select(IngestionRun))
    assert run.dataset == "filings" and run.provider == "sec_edgar"
    k = filings[1]
    assert k.form == "8-K" and k.items == ["2.02", "1.03"] and k.cik == "0000000123"
    assert k.available_at == datetime(2024, 7, 9, 16, 5, tzinfo=NY)
    assert k.document_url == (
        "https://www.sec.gov/Archives/edgar/data/123/000000012324000002/ex8k.htm"
    )
    again = ingestion.ingest_filings(["ACME"], forms=["8-K"])
    assert again.rows_received == 1 and again.rows_inserted == 0


def test_filings_need_a_user_agent(db, loaded):
    with pytest.raises(ConfigurationError, match="SEC_EDGAR_USER_AGENT"):
        _ingestion(db, loaded, factory=None).ingest_filings(["ACME"])
    with pytest.raises(ConfigurationError, match="SEC_EDGAR_USER_AGENT"):
        TextAnalysisService(db, loaded, FixedClock(NOW), None).score_filings()


@respx.mock
def test_score_filings_stores_only_the_score(db, loaded, text):
    _mock_edgar()
    _ingestion(db, loaded).ingest_filings(["ACME"])
    doc = respx.get("https://www.sec.gov/Archives/edgar/data/123/000000012324000002/ex8k.htm")
    doc.mock(
        return_value=httpx.Response(
            200, text="<p>Revenue declined; the company filed for bankruptcy.</p>"
        )
    )
    out = text.score_filings(actor="cli")
    assert out == {"scored": 1, "failed": [], "pending": 1}  # 10-Q is not a document form
    with db.session() as s:
        k = s.scalar(select(SecFiling).where(SecFiling.form == "8-K"))
    assert k.sentiment["label"] == "negative" and k.sentiment["matched"] == [
        "declined",
        "bankruptcy",
    ]
    assert k.sentiment["truncated"] is False and "text" not in k.sentiment
    assert text.score_filings()["pending"] == 0
    listed = text.list_filings(symbol="ACME")
    assert [f["form"] for f in listed] == ["8-K", "10-Q"] and listed[0]["sentiment"]["score"] < 0
    assert (
        text.list_filings(symbol="ACME", as_of=datetime(2024, 6, 1, tzinfo=UTC))[0]["form"]
        == "10-Q"
    )


@respx.mock
def test_score_filings_records_download_failures(db, loaded, text):
    _mock_edgar()
    _ingestion(db, loaded).ingest_filings(["ACME"])
    respx.get("https://www.sec.gov/Archives/edgar/data/123/000000012324000002/ex8k.htm").mock(
        return_value=httpx.Response(404)
    )
    out = text.score_filings()
    assert out["scored"] == 0 and out["failed"][0]["accession_number"] == "0000000123-24-000002"


@respx.mock
def test_detect_events_from_every_source(db, loaded, text):
    _mock_edgar()
    _ingestion(db, loaded).ingest_filings(["ACME"])
    add_news(
        db,
        news("n1", "Acme raises full-year guidance", NOW - timedelta(days=2)),
        news("n2", "Acme opens an office", NOW - timedelta(days=1)),
    )
    with db.session() as s:
        ids = {"ACME": InstrumentRepository(s).get_or_create("ACME", NOW).id}
        EarningsRepository(s).upsert(
            [
                EarningsRecord(
                    "ACME",
                    "fake",
                    date(2024, 7, 9),
                    EarningsTime.AFTER_CLOSE,
                    eps_estimate=1.0,
                    eps_actual=0.8,
                ),
                # Reported tomorrow: not knowable yet, no event.
                EarningsRecord(
                    "ACME",
                    "fake",
                    date(2024, 7, 11),
                    EarningsTime.BEFORE_OPEN,
                    eps_estimate=1.0,
                    eps_actual=1.5,
                ),
            ],
            ids,
            NOW,
        )
    out = text.detect_events(actor="cli")
    assert out["by_type"] == {
        "guidance_raised": 1,
        "earnings_surprise": 1,
        "earnings_report": 1,
        "bankruptcy": 1,
    }
    assert out["inserted"] == 4 and out["by_source"] == {"news": 1, "earnings": 1, "sec_filing": 2}
    assert text.detect_events()["inserted"] == 0  # idempotent
    events = text.list_events(symbol="acme")
    assert len(events) == 4
    surprise = next(e for e in events if e["event_type"] == "earnings_surprise")
    assert surprise["direction"] == -1 and surprise["details"]["available_at_estimated"] is True
    assert surprise["available_at"] == datetime(2024, 7, 9, 18, 0, tzinfo=NY)
    assert [e["event_type"] for e in text.list_events(source="sec_filing")] in (
        ["earnings_report", "bankruptcy"],
        ["bankruptcy", "earnings_report"],
    )
    # Point in time: two days ago only the guidance story existed.
    past = text.list_events(as_of=NOW - timedelta(days=2))
    assert [e["event_type"] for e in past] == ["guidance_raised"]
    with pytest.raises(ValueError, match="source must be one of"):
        text.list_events(source="twitter")
    later = text.detect_events(since=NOW - timedelta(hours=12))
    assert later["found"] == 0 and later["since"] == (NOW - timedelta(hours=12)).isoformat()
    sentiment = text.symbol_sentiment("ACME")
    assert {e["event_type"] for e in sentiment["events"]} >= {"guidance_raised", "bankruptcy"}
    assert sentiment["filings"][0]["form"] == "8-K"


def test_model_with_sentiment_features(db, calendar):
    """tech-sent-v1 trains and predicts with news features taken point in time."""
    start = start_for(calendar, NOW.date(), 420)
    for i, symbol in enumerate(SYMBOLS):
        frame = ar1_frame(calendar, 420, phi=-0.3, seed=200 + i, start=start)
        store_frame(db, symbol, frame, NOW)
        # One invented story every 20 sessions, published 2 hours before the close.
        add_news(
            db,
            *(
                news(
                    f"{symbol}-{k}",
                    "beats estimates" if k % 2 else "misses estimates",
                    ts - timedelta(hours=2),
                    symbols=(symbol,),
                )
                for k, ts in enumerate(frame["available_at"].iloc[::20])
            ),
        )
    ai = service(db, calendar, config(feature_set="tech-sent-v1"))
    m = train(ai, calendar.sessions(start, NOW.date()))
    assert m["feature_set"] == "tech-sent-v1" and m["data"]["news_articles"] == 6 * 21
    assert "sent_score" in m["explain"]["permutation_importance"]
    p = ai.predict("AR0", model_id=m["id"])
    assert set(p["features"]) >= {"sent_score", "sent_count"}
    # The last story is 20 sessions old at most; a 72-hour window is usually empty.
    assert p["features"]["sent_count"]["value"] >= 0
