import dataclasses
from datetime import UTC, date, datetime, timedelta

import pytest

from backend.core.enums import (
    Adjustment,
    DataFeedType,
    EarningsTime,
    IngestionStatus,
    StatementType,
    Timeframe,
)
from backend.core.errors import LockNotAcquiredError, ProviderAuthError, ProviderUnavailableError
from backend.data.ingestion import IngestionService
from backend.data.models import (
    EarningsRecord,
    EconomicObservationRecord,
    FinancialStatementRecord,
    InstrumentInfo,
    NewsItem,
)
from backend.data.providers.registry import ProviderRegistry
from backend.database.repositories.market import (
    BarRepository,
    EarningsRepository,
    EconomicRepository,
    FinancialsRepository,
    InstrumentRepository,
    NewsRepository,
)
from backend.database.repositories.system import AuditRepository, IngestionRunRepository
from tests.fixtures import FakeProvider, synthetic_daily_bars

START = datetime(2024, 6, 3, 4, 0, tzinfo=UTC)


@pytest.fixture
def provider(clock, calendar):
    p = FakeProvider(clock, calendar)
    for sym in ("AAPL", "MSFT"):
        p.bars[sym] = synthetic_daily_bars(sym, date(2024, 6, 3), date(2024, 7, 10), calendar)
    return p


@pytest.fixture
def service(db, provider, trading_config, clock, calendar, cache):
    registry = ProviderRegistry({"fake": provider}, {})
    return IngestionService(db, registry, trading_config, clock, calendar, cache)


def stored(db, symbol, adjustment=Adjustment.ALL):
    with db.session() as s:
        inst = InstrumentRepository(s).get(symbol)
        return BarRepository(s).get(inst.id, Timeframe.DAY_1, adjustment) if inst else []


def test_ingest_bars_end_to_end(db, service, provider):
    result = service.ingest_bars(["AAPL", "msft"], start=START, triggered_by="tester")
    assert result.status is IngestionStatus.SUCCEEDED
    assert result.rows_inserted == result.rows_received == 2 * len(provider.bars["AAPL"])
    rows = stored(db, "AAPL")
    assert len(rows) == len(provider.bars["AAPL"])
    assert all(r.feed_type == DataFeedType.HISTORICAL.value for r in rows[:-1])
    assert rows[-1].available_at == datetime(2024, 7, 10, 20, 0, tzinfo=UTC)
    with db.session() as s:
        run = IngestionRunRepository(s).get(result.run_id)
        assert run.status == "succeeded" and run.finished_at is not None
        assert run.parameters["symbols"] == ["AAPL", "MSFT"]
        audit = AuditRepository(s).list(action="ingestion.completed")
        assert audit[0].actor == "tester" and audit[0].entity_id == str(result.run_id)


def test_reingestion_inserts_nothing(service):
    service.ingest_bars(["AAPL"], start=START)
    again = service.ingest_bars(["AAPL"], start=START, mode="full")
    assert again.rows_inserted == 0 and again.status is IngestionStatus.SUCCEEDED


def test_explicit_availability_cannot_be_moved_before_close_or_backdated(
    db, service, provider, calendar
):
    bars = provider.bars["AAPL"][:2]
    close = calendar.bar_available_at(bars[0].ts, Timeframe.DAY_1)
    later = calendar.bar_available_at(bars[1].ts, Timeframe.DAY_1) + timedelta(hours=1)
    provider.bars["AAPL"] = [
        dataclasses.replace(bars[0], available_at=close - timedelta(hours=1)),
        dataclasses.replace(bars[1], available_at=later),
    ]
    assert service.ingest_bars(["AAPL"], start=START).rows_inserted == 2
    assert [row.available_at for row in stored(db, "AAPL")] == [close, later]


def test_incremental_fetches_from_last_bar(db, service, provider, clock):
    service.ingest_bars(["AAPL"], start=START, end=datetime(2024, 7, 1, 23, tzinfo=UTC))
    provider.calls.clear()
    result = service.ingest_bars(["AAPL"], start=START)
    _, _, fetch_start, _ = provider.calls[0]
    assert fetch_start == stored(db, "AAPL")[0].ts.replace(month=7, day=1)  # overlap one bar
    assert result.rows_inserted == 6  # 07-02, 07-03, 07-05, 07-08, 07-09, 07-10


def test_partial_bar_is_never_stored(db, service, provider, clock):
    clock.set(datetime(2024, 7, 10, 15, 0, tzinfo=UTC))  # session in progress
    result = service.ingest_bars(["AAPL"], start=START)
    assert result.rows_skipped_incomplete == 1
    assert date(2024, 7, 10) not in {r.ts.date() for r in stored(db, "AAPL")}
    clock.set(datetime(2024, 7, 10, 22, 0, tzinfo=UTC))
    later = service.ingest_bars(["AAPL"], start=START)
    assert later.rows_inserted == 1


def test_invalid_rows_rejected_and_reported(db, service, provider, calendar):
    bad = dataclasses.replace(provider.bars["AAPL"][5], high=1.0)
    holiday = dataclasses.replace(
        provider.bars["AAPL"][0], ts=calendar.daily_bar_timestamp(date(2024, 6, 19))
    )
    provider.bars["AAPL"] = [*provider.bars["AAPL"][:5], bad, *provider.bars["AAPL"][6:], holiday]
    result = service.ingest_bars(["AAPL"], start=START)
    assert result.status is IngestionStatus.PARTIAL
    assert result.rows_rejected == 2
    codes = {i["code"] for i in result.issues}
    assert {"high_below_low", "non_session_date", "missing_sessions"} <= codes
    with db.session() as s:
        run = IngestionRunRepository(s).get(result.run_id)
        assert run.rows_rejected == 2 and run.status == "partial"


def test_adjustment_change_triggers_full_refresh(db, service, provider, calendar):
    service.ingest_bars(["AAPL"], start=START, end=datetime(2024, 7, 1, 23, tzinfo=UTC))
    # A 2:1 split re-bases the whole adjusted history at the provider.
    provider.bars["AAPL"] = synthetic_daily_bars(
        "AAPL", date(2024, 6, 3), date(2024, 7, 10), calendar, scale=0.5
    )
    result = service.ingest_bars(["AAPL"], start=START)
    assert "adjustment_changed" in {i["code"] for i in result.issues}
    rows = stored(db, "AAPL")
    assert [r.close for r in rows] == pytest.approx([b.close for b in provider.bars["AAPL"]])


def test_raw_mismatch_keeps_stored_value(db, service, provider, calendar):
    raw = synthetic_daily_bars(
        "AAPL", date(2024, 6, 3), date(2024, 7, 10), calendar, adjustment=Adjustment.RAW
    )
    provider.bars["AAPL"] = raw[:20]
    service.ingest_bars(["AAPL"], start=START, adjustment=Adjustment.RAW)
    original = stored(db, "AAPL", Adjustment.RAW)[-1].close
    provider.bars["AAPL"] = [
        *raw[:19],
        dataclasses.replace(raw[19], close=raw[19].close * 1.01, high=raw[19].high * 1.02),
        *raw[20:],
    ]
    result = service.ingest_bars(["AAPL"], start=START, adjustment=Adjustment.RAW)
    assert "stored_bar_mismatch" in {i["code"] for i in result.issues}
    assert stored(db, "AAPL", Adjustment.RAW)[19].close == pytest.approx(original)


def test_one_symbol_failure_is_partial(db, service, provider):
    provider.errors["MSFT"] = ProviderUnavailableError("fake", "HTTP 503 after retries")
    result = service.ingest_bars(["AAPL", "MSFT"], start=START)
    assert result.status is IngestionStatus.PARTIAL
    assert result.symbols_failed == ["MSFT"] and result.symbols_succeeded == ["AAPL"]
    assert len(stored(db, "AAPL")) > 0


def test_auth_error_aborts_run(service, provider):
    provider.errors["AAPL"] = ProviderAuthError("fake", "HTTP 401")
    result = service.ingest_bars(["AAPL", "MSFT"], start=START)
    assert result.status is IngestionStatus.FAILED
    assert [c for c in provider.calls if c[0] == "bars" and c[1] == "MSFT"] == []


def test_concurrent_ingestion_is_locked(service, cache):
    with cache.lock("ingest:bars:fake:1Day:all"):
        with pytest.raises(LockNotAcquiredError):
            service.ingest_bars(["AAPL"], start=START)


def test_unexpected_exception_recorded(db, service, provider):
    provider.errors["AAPL"] = RuntimeError("bug")
    result = service.ingest_bars(["AAPL"], start=START)
    assert result.status is IngestionStatus.FAILED and "RuntimeError" in result.error
    with db.session() as s:
        assert IngestionRunRepository(s).get(result.run_id).status == "failed"


def test_ingest_news(db, service, provider, clock):
    now = clock.now()
    provider.news = [
        NewsItem(
            provider="fake",
            provider_id="1",
            headline="ok",
            published_at=now - timedelta(hours=3),
            symbols=("AAPL", "BTC/USD"),
        ),
        NewsItem(
            provider="fake", provider_id="2", headline="", published_at=now - timedelta(hours=2)
        ),
    ]
    result = service.ingest_news(["AAPL"], start=now - timedelta(days=1))
    assert result.rows_inserted == 1 and result.rows_rejected == 1
    with db.session() as s:
        article = NewsRepository(s).list(symbol="AAPL")[0]
        assert article.symbols == ["AAPL"]  # invalid ticker dropped


def test_news_preserves_a_later_observed_availability(db, service, provider, clock):
    now = clock.now()
    published = now - timedelta(hours=3)
    available = now - timedelta(hours=1)
    provider.news = [
        NewsItem(
            provider="fake",
            provider_id="late-story",
            headline="Late availability",
            published_at=published,
            available_at=available,
            symbols=("AAPL",),
        )
    ]
    assert service.ingest_news(["AAPL"], start=published).rows_inserted == 1
    with db.session() as s:
        repo = NewsRepository(s)
        assert repo.list(symbol="AAPL", as_of=published + timedelta(hours=1)) == []
        assert repo.list(symbol="AAPL", as_of=now)[0].available_at == available


def test_ingest_earnings_financials_economic_instruments(db, service, provider, clock):
    now = clock.now()
    provider.earnings = [
        EarningsRecord(
            symbol="AAPL",
            provider="fake",
            report_date=date(2024, 8, 1),
            time_of_day=EarningsTime.AFTER_CLOSE,
            eps_estimate=1.0,
        )
    ]
    r = service.ingest_earnings(["AAPL"], start=date(2024, 7, 1), end=date(2024, 9, 1))
    assert r.rows_inserted == 1
    provider.earnings = [dataclasses.replace(provider.earnings[0], eps_actual=1.2)]
    service.ingest_earnings(["AAPL"], start=date(2024, 7, 1), end=date(2024, 9, 1))
    with db.session() as s:
        events = EarningsRepository(s).list()
        assert len(events) == 1 and events[0].eps_actual == 1.2  # estimate updated to actual

    provider.financials["AAPL"] = [
        FinancialStatementRecord(
            symbol="AAPL",
            provider="fake",
            statement_type=StatementType.BALANCE,
            fiscal_period="Q1",
            period_end=date(2024, 3, 31),
            available_at=now,
            available_at_estimated=True,
            line_items={"assets": 1.0},
        )
    ]
    assert service.ingest_financials(["AAPL"]).rows_inserted == 1
    with db.session() as s:
        inst = InstrumentRepository(s).get("AAPL")
        assert FinancialsRepository(s).list(inst.id)[0].line_items == {"assets": 1.0}

    provider.economic["CPI"] = [
        EconomicObservationRecord(
            series_id="CPI",
            observation_date=date(2024, 5, 1),
            value=3.0,
            provider="fake",
            available_at=now,
            available_at_estimated=True,
        )
    ]
    assert service.ingest_economic(["cpi"]).rows_inserted == 1
    with db.session() as s:
        assert EconomicRepository(s).list("CPI")[0].value == 3.0

    provider.instruments["AAPL"] = InstrumentInfo(
        symbol="AAPL",
        provider="fake",
        name="Test Co",
        sector="Tech",
        listed_date=date(1980, 12, 12),
    )
    assert service.ingest_instruments(["AAPL"]).status is IngestionStatus.SUCCEEDED
    with db.session() as s:
        inst = InstrumentRepository(s).get("AAPL")
        assert (inst.name, inst.sector, inst.source) == ("Test Co", "Tech", "fake")
