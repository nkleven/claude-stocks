"""Lexicon sentiment, provider scores, aggregation, event rules and EDGAR parsing.

All headlines and filings here are invented test strings, not real news.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import httpx
import pytest
import respx

from backend.ai.events import (
    DETECTOR_VERSION,
    earnings_available_at,
    earnings_event,
    filing_events,
    news_events,
)
from backend.ai.sentiment import (
    LEXICON,
    NEGATIVE,
    POSITIVE,
    ScoredItem,
    aggregate,
    article_text,
    combined_score,
    label_for,
    provider_score,
)
from backend.core.calendar import NY
from backend.core.errors import ConfigurationError, ProviderAuthError
from backend.data.providers.sec_edgar import (
    SecEdgarClient,
    document_path,
    html_to_text,
    parse_acceptance,
    parse_submissions,
)

T0 = datetime(2024, 3, 1, 21, 0, tzinfo=UTC)


# -- lexicon ----------------------------------------------------------------------------------


def test_lexicon_scores_and_explains():
    s = LEXICON.score("Acme beats estimates as revenue growth accelerates")
    assert s.positive == 3 and s.negative == 0 and s.label == "positive"
    assert s.score == pytest.approx(3 / 5) and s.matched == ("beats", "growth", "accelerates")
    s = LEXICON.score("Acme shares plunge after guidance cut and SEC probe")
    assert s.negative == 3 and s.label == "negative" and s.score == pytest.approx(-3 / 5)
    neutral = LEXICON.score("Acme to hold annual meeting on Tuesday")
    assert neutral.score == 0 and neutral.label == "neutral" and neutral.matched == ()


def test_negation_flips_polarity_within_three_words():
    s = LEXICON.score("Acme did not miss estimates")
    assert s.positive == 1 and s.negative == 0 and s.matched == ("not miss",)
    s = LEXICON.score("Results weren't strong")
    assert s.negative == 1 and s.matched == ("not strong",)
    # Out of scope: four words later the negation no longer applies.
    s = LEXICON.score("no change to the plan, profit rose")
    assert s.positive == 2 and s.negative == 0


def test_one_word_is_weak_evidence():
    assert LEXICON.score("Profit").score == pytest.approx(1 / 3)
    assert label_for(0.15) == "neutral" and label_for(0.16) == "positive"
    assert label_for(-0.2) == "negative"
    assert not (POSITIVE & NEGATIVE)
    assert article_text("Head", None) == "Head." and article_text("H", "S") == "H. S"


def test_provider_scores():
    av = {
        "overall_score": 0.2,
        "tickers": [{"ticker": "AAPL", "score": 0.45}, {"ticker": "MSFT", "score": None}],
    }
    assert provider_score("AAPL", av) == 0.45
    assert provider_score("MSFT", av) == 0.2  # no ticker score: overall
    assert provider_score("AAPL", {"tickers": [{"ticker": "AAPL", "score": 7}]}) == 1.0
    poly = {"insights": [{"ticker": "AAPL", "sentiment": "negative"}]}
    assert provider_score("AAPL", poly) == -1.0 and provider_score("MSFT", poly) is None
    assert provider_score("AAPL", None) is None and provider_score("AAPL", {"x": 1}) is None
    assert combined_score(0.5, None) == 0.5 and combined_score(0.5, -0.5) == 0


def test_aggregate_is_point_in_time_and_decayed():
    items = [
        ScoredItem(T0 - timedelta(hours=100), 1.0, 1.0, None),  # outside 72h
        ScoredItem(T0 - timedelta(hours=24), 1.0, 1.0, None),
        ScoredItem(T0, -0.5, -0.5, 0.2),
        ScoredItem(T0 + timedelta(seconds=1), 1.0, 1.0, None),  # not yet available
    ]
    out = aggregate(items, T0, lookback_hours=72, half_life_hours=24)
    assert out["count"] == 2 and out["with_provider_score"] == 1
    assert out["score"] == pytest.approx((0.5 * 1.0 + 1.0 * -0.5) / 1.5)
    assert out["positive"] == 1 and out["negative"] == 1
    assert out["latest_available_at"] == T0.isoformat()
    empty = aggregate([], T0, lookback_hours=72, half_life_hours=24)
    assert empty["score"] is None and empty["count"] == 0


# -- events ------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("headline", "expected"),
    [
        ("Acme raises full-year guidance after strong quarter", {"guidance_raised"}),
        ("Acme cuts its 2025 outlook", {"guidance_lowered"}),
        ("Acme tops estimates in second-quarter results", {"earnings_beat", "earnings_report"}),
        ("Acme misses Q3 earnings expectations", {"earnings_miss", "earnings_report"}),
        ("Acme agrees to acquire Widget Co for $2 billion", {"merger_acquisition"}),
        ("Analyst upgrades Acme to buy", {"analyst_upgrade"}),
        ("Bank lowers Acme price target to $90", {"price_target_lowered"}),
        ("Acme price target raised at Broker", {"price_target_raised"}),
        ("Acme opens a new office in Denver", set()),
    ],
)
def test_news_rules(headline, expected):
    events = news_events(
        article_id=7,
        symbols=["ACME"],
        headline=headline,
        published_at=T0,
        available_at=T0 + timedelta(minutes=1),
    )
    assert {e.event_type for e in events} == expected
    for e in events:
        assert e.source == "news" and e.source_ref == "7" and e.details["matched"]
        assert e.available_at == T0 + timedelta(minutes=1) and 0 < e.confidence <= 0.6


def test_news_events_for_every_linked_symbol():
    events = news_events(
        article_id=1,
        symbols=["AAA", "BBB"],
        headline="Analyst downgrades AAA and BBB",
        published_at=T0,
        available_at=T0,
    )
    assert [(e.symbol, e.direction) for e in events] == [("AAA", -1), ("BBB", -1)]
    row = events[0].row(T0)
    assert row["detector_version"] == DETECTOR_VERSION and row["created_at"] == T0


def test_earnings_surprises_and_their_availability():
    day = date(2024, 5, 2)
    assert earnings_available_at(day, "bmo") == datetime(2024, 5, 2, 9, 30, tzinfo=NY)
    assert earnings_available_at(day, "amc") == datetime(2024, 5, 2, 18, 0, tzinfo=NY)
    assert earnings_available_at(day, "weird") == datetime(2024, 5, 2, 23, 59, tzinfo=NY)
    beat = earnings_event(
        record_id=3,
        symbol="ACME",
        report_date=day,
        time_of_day="amc",
        eps_estimate=1.0,
        eps_actual=1.2,
        fiscal_year=2024,
        fiscal_quarter=1,
    )
    assert beat.direction == 1 and beat.details["surprise_pct"] == pytest.approx(0.2)
    assert beat.title == "ACME Q1 2024 EPS 1.2 beat the 1 estimate"
    miss = earnings_event(
        record_id=4,
        symbol="ACME",
        report_date=day,
        time_of_day="bmo",
        eps_estimate=-0.5,
        eps_actual=-0.6,
    )
    assert miss.direction == -1 and miss.details["surprise_pct"] == pytest.approx(-0.2)
    inline = earnings_event(
        record_id=5,
        symbol="ACME",
        report_date=day,
        time_of_day="bmo",
        eps_estimate=1.0,
        eps_actual=1.004,
    )
    assert inline.direction == 0  # within half a percent
    assert (
        earnings_event(
            record_id=6,
            symbol="ACME",
            report_date=day,
            time_of_day="bmo",
            eps_estimate=1.0,
            eps_actual=None,
        )
        is None
    )


def test_filing_events():
    kw = {
        "filing_id": 9,
        "symbol": "ACME",
        "accession_number": "0000000001-24-000001",
        "accepted_at": T0,
        "available_at": T0,
    }
    found = filing_events(form="8-K", items=["2.02", "9.01", "5.02"], **kw)
    assert [(e.event_type, e.details["item"]) for e in found] == [
        ("earnings_report", "2.02"),
        ("executive_change", "5.02"),
    ]
    assert filing_events(form="8-K/A", items=["4.02"], **kw)[0].direction == -1
    assert filing_events(form="S-4", items=[], **kw)[0].event_type == "merger_acquisition"
    assert filing_events(form="10-Q", items=[], **kw) == []


# -- EDGAR -------------------------------------------------------------------------------------

SUBMISSIONS = {
    "cik": "320193",
    "name": "Example Issuer",
    "filings": {
        "recent": {
            "accessionNumber": [
                "0000320193-24-000081",
                "0000320193-24-000070",
                "bad-accession",
                "0000320193-24-000060",
            ],
            "filingDate": ["2024-05-02", "2024-04-01", "2024-03-01", "2024-02-01"],
            "reportDate": ["2024-05-02", "", "", "2023-12-30"],
            "acceptanceDateTime": [
                "2024-05-02T16:30:42.000Z",
                "2024-04-01T09:00:00.000Z",
                "2024-03-01T09:00:00.000Z",
                "2024-02-01T18:01:02.000Z",
            ],
            "form": ["8-K", "4", "8-K", "10-Q"],
            "items": ["2.02,9.01", "", "", ""],
            "primaryDocument": ["a8-k.htm", "x.xml", "y.htm", "../../etc/passwd"],
            "primaryDocDescription": ["8-K", "", "", "10-Q"],
        }
    },
}


def test_acceptance_time_is_read_as_eastern():
    assert parse_acceptance("2024-05-02T16:30:42.000Z") == datetime(
        2024, 5, 2, 20, 30, 42, tzinfo=UTC
    )
    assert parse_acceptance("2024-01-10T16:30:42.000Z") == datetime(
        2024, 1, 10, 21, 30, 42, tzinfo=UTC
    )


def test_parse_submissions():
    filings = parse_submissions(SUBMISSIONS, {"8-K", "10-Q"})
    assert [f.accession_number for f in filings] == [
        "0000320193-24-000081",
        "0000320193-24-000060",
    ]  # the Form 4 is not wanted; the malformed accession is skipped
    k = filings[0]
    assert k.cik == "0000320193" and k.items == ("2.02", "9.01")
    assert k.filing_date == date(2024, 5, 2) and k.report_date == date(2024, 5, 2)
    assert k.available_at == datetime(2024, 5, 2, 20, 30, 42, tzinfo=UTC)
    assert k.document_path() == "/Archives/edgar/data/320193/000032019324000081/a8-k.htm"
    q = filings[1]
    assert q.primary_document is None and q.document_path() is None  # unsafe name dropped
    assert len(parse_submissions(SUBMISSIONS)) == 3
    assert document_path("1", "0000000001-24-000001", None) is None


def test_html_to_text():
    html = "<html><head><title>x</title><style>p{}</style></head><body><p>Net income&nbsp;rose</p>"
    html += "<script>evil()</script><div>strongly</div></body></html>"
    assert html_to_text(html) == "Net income rose strongly"
    assert html_to_text("plain   text\n here") == "plain text here"


def test_client_needs_a_user_agent():
    with pytest.raises(ConfigurationError, match="SEC_EDGAR_USER_AGENT"):
        SecEdgarClient(None)


@respx.mock
def test_client_requests():
    ua = "Test Operator ops@example.com"
    tickers = respx.get("https://www.sec.gov/files/company_tickers.json").mock(
        return_value=httpx.Response(
            200,
            json={
                "0": {"cik_str": 320193, "ticker": "ACME", "title": "Acme"},
                "1": {"cik_str": 1067983, "ticker": "BRK-B", "title": "B"},
                "2": {"bad": True},
            },
        )
    )
    subs = respx.get("https://data.sec.gov/submissions/CIK0000320193.json").mock(
        return_value=httpx.Response(200, json=SUBMISSIONS)
    )
    doc = respx.get(
        "https://www.sec.gov/Archives/edgar/data/320193/000032019324000081/a8-k.htm"
    ).mock(return_value=httpx.Response(200, text="<p>Revenue grew strongly</p>" + "x" * 50))
    with SecEdgarClient(ua, sleep=lambda s: None) as client:
        assert client.cik_for("acme") == "0000320193" and client.cik_for("BRK.B") == "0001067983"
        assert client.cik_for("NOPE") is None
        assert tickers.call_count == 1  # cached
        filings = client.recent_filings("320193", {"8-K"})
        assert [f.form for f in filings] == ["8-K"]
        text, truncated = client.document_text(filings[0].document_path(), max_bytes=30)
        assert truncated is True and text.startswith("Revenue grew strongly")
        with pytest.raises(ValueError, match="not an EDGAR archive document path"):
            client.document_text("/etc/passwd", max_bytes=10)
        with pytest.raises(ValueError, match="invalid CIK"):
            client.recent_filings("12; drop")
    assert subs.calls[0].request.headers["User-Agent"] == ua
    assert doc.calls[0].request.headers["User-Agent"] == ua


@respx.mock
def test_client_errors_are_provider_errors():
    respx.get("https://www.sec.gov/files/company_tickers.json").mock(
        return_value=httpx.Response(403, text="Undeclared automated tool")
    )
    with SecEdgarClient("Test ops@example.com", sleep=lambda s: None) as client:
        with pytest.raises(ProviderAuthError, match="HTTP 403"):
            client.company_tickers()
