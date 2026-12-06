from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError

from backend.core.enums import Adjustment, Role, StatementType, Timeframe
from backend.data.models import EconomicObservationRecord, FinancialStatementRecord, NewsItem
from backend.database.models import PriceBar
from backend.database.repositories.market import (
    BarRepository,
    EconomicRepository,
    FinancialsRepository,
    InstrumentRepository,
    NewsRepository,
)
from backend.database.repositories.system import AuditRepository, UserRepository
from tests.fixtures import synthetic_daily_bars

NOW = datetime(2024, 7, 10, 22, 0, tzinfo=UTC)


def _store(db, calendar, bars, policy="ignore"):
    with db.session() as s:
        inst = InstrumentRepository(s).get_or_create(bars[0].symbol, NOW)
        avail = [calendar.bar_available_at(b.ts, b.timeframe) for b in bars]
        return inst.id, BarRepository(s).upsert(inst.id, bars, avail, NOW, policy=policy)


def test_bar_upsert_is_idempotent(db, calendar):
    bars = synthetic_daily_bars("AAPL", date(2024, 1, 2), date(2024, 6, 28), calendar)
    _, inserted = _store(db, calendar, bars)
    assert inserted == len(bars) == 124
    _, again = _store(db, calendar, bars)
    assert again == 0
    with db.session() as s:
        assert s.scalar(text("SELECT count(*) FROM price_bars")) == len(bars)


def test_bar_update_policy_overwrites(db, calendar):
    bars = synthetic_daily_bars("AAPL", date(2024, 1, 2), date(2024, 1, 31), calendar)
    inst_id, _ = _store(db, calendar, bars)
    rebased = synthetic_daily_bars("AAPL", date(2024, 1, 2), date(2024, 1, 31), calendar, scale=0.5)
    _, affected = _store(db, calendar, rebased, policy="update")
    assert affected == len(bars)
    with db.session() as s:
        stored = BarRepository(s).get(inst_id, Timeframe.DAY_1, Adjustment.ALL)
    assert stored[0].close == pytest.approx(rebased[0].close)


def test_timestamps_round_trip_as_utc(db, calendar):
    bars = synthetic_daily_bars("AAPL", date(2024, 3, 8), date(2024, 3, 12), calendar)
    inst_id, _ = _store(db, calendar, bars)
    with db.session() as s:
        stored = BarRepository(s).get(inst_id, Timeframe.DAY_1, Adjustment.ALL)
    assert [r.ts for r in stored] == [b.ts for b in bars]
    assert all(r.ts.tzinfo is not None and r.ts.utcoffset() == timedelta(0) for r in stored)


def test_as_of_prevents_look_ahead(db, calendar):
    bars = synthetic_daily_bars("AAPL", date(2024, 7, 1), date(2024, 7, 10), calendar)
    inst_id, _ = _store(db, calendar, bars)
    # 2024-07-09 at 15:00 ET: the 07-09 bar is not complete yet.
    as_of = datetime(2024, 7, 9, 19, 0, tzinfo=UTC)
    with db.session() as s:
        visible = BarRepository(s).get(inst_id, Timeframe.DAY_1, Adjustment.ALL, as_of=as_of)
    assert calendar.local_date(visible[-1].ts) == date(2024, 7, 8)
    with db.session() as s:
        last3 = BarRepository(s).get(inst_id, Timeframe.DAY_1, Adjustment.ALL, limit=3)
        frame = BarRepository(s).get_frame(inst_id, Timeframe.DAY_1, Adjustment.ALL)
    assert [calendar.local_date(r.ts) for r in last3] == [
        date(2024, 7, 8),
        date(2024, 7, 9),
        date(2024, 7, 10),
    ]
    assert len(frame) == len(bars) and frame.index.is_monotonic_increasing


def test_database_check_constraints(db, calendar):
    with pytest.raises(IntegrityError):
        with db.session() as s:
            inst = InstrumentRepository(s).get_or_create("AAPL", NOW)
            s.add(
                PriceBar(
                    instrument_id=inst.id,
                    timeframe="1Day",
                    adjustment="raw",
                    ts=calendar.daily_bar_timestamp(date(2024, 7, 9)),
                    open=10,
                    high=9,
                    low=11,
                    close=10,
                    volume=1,
                    provider="t",
                    feed_type="historical",
                    available_at=NOW,
                    ingested_at=NOW,
                )
            )


def test_naive_datetimes_rejected_on_write(db):
    with pytest.raises(Exception, match="naive"):
        with db.session() as s:
            InstrumentRepository(s).get_or_create("AAPL", datetime(2024, 1, 1))


def test_universe_membership_point_in_time(db):
    with db.session() as s:
        repo = InstrumentRepository(s)
        repo.add_membership("sp_test", "AAA", date(2010, 1, 1), None, "test", NOW)
        repo.add_membership("sp_test", "BBB", date(2010, 1, 1), date(2015, 6, 30), "test", NOW)
        repo.add_membership("sp_test", "CCC", date(2016, 1, 1), None, "test", NOW)
        assert repo.universe_as_of("sp_test", date(2014, 1, 1)) == ["AAA", "BBB"]
        assert repo.universe_as_of("sp_test", date(2020, 1, 1)) == ["AAA", "CCC"]


def test_news_dedup_and_symbol_lookup(db):
    item = NewsItem(
        provider="p",
        provider_id="1",
        headline="h",
        published_at=NOW - timedelta(hours=1),
        symbols=("AAPL", "MSFT"),
    )
    future = NewsItem(
        provider="p",
        provider_id="2",
        headline="later",
        published_at=NOW + timedelta(hours=2),
        symbols=("AAPL",),
    )
    with db.session() as s:
        assert NewsRepository(s).upsert([item, future], NOW) == 2
        assert NewsRepository(s).upsert([item], NOW) == 0
    with db.session() as s:
        repo = NewsRepository(s)
        assert [a.provider_id for a in repo.list(symbol="MSFT")] == ["1"]
        # An item stamped in the future is not available before it was ingested.
        stored_future = next(a for a in repo.list(symbol="AAPL") if a.provider_id == "2")
        assert stored_future.available_at == NOW
        assert {
            a.provider_id for a in repo.list(symbol="AAPL", as_of=NOW - timedelta(minutes=1))
        } == {"1"}


def test_financials_and_economic_first_seen_wins(db):
    fs = FinancialStatementRecord(
        symbol="AAPL",
        provider="p",
        statement_type=StatementType.INCOME,
        fiscal_period="Q1",
        period_end=date(2024, 3, 31),
        available_at=datetime(2024, 5, 3, tzinfo=UTC),
        available_at_estimated=False,
        line_items={"revenues": 1.0},
    )
    with db.session() as s:
        ids = {"AAPL": InstrumentRepository(s).get_or_create("AAPL", NOW).id}
        assert FinancialsRepository(s).upsert([fs], ids, NOW) == 1
        assert FinancialsRepository(s).upsert([fs], ids, NOW) == 0
        assert (
            FinancialsRepository(s).list(ids["AAPL"], as_of=datetime(2024, 5, 1, tzinfo=UTC)) == []
        )
    obs = EconomicObservationRecord(
        series_id="CPI",
        observation_date=date(2024, 5, 1),
        value=1.0,
        provider="p",
        available_at=datetime(2024, 6, 15, tzinfo=UTC),
        available_at_estimated=True,
    )
    revised = EconomicObservationRecord(
        series_id="CPI",
        observation_date=date(2024, 5, 1),
        value=2.0,
        provider="p",
        available_at=datetime(2024, 7, 15, tzinfo=UTC),
        available_at_estimated=True,
    )
    with db.session() as s:
        EconomicRepository(s).upsert([obs], NOW)
        EconomicRepository(s).upsert([revised], NOW)
        stored = EconomicRepository(s).list("CPI")
    assert [o.value for o in stored] == [1.0]


def test_users_and_audit(db):
    with db.session() as s:
        UserRepository(s).create("alice", "hash", Role.ADMIN, NOW)
        AuditRepository(s).record("alice", "user.created", NOW, "user", "alice", {"role": "admin"})
    with db.session() as s:
        assert UserRepository(s).get("alice").role == "admin"
        assert UserRepository(s).count() == 1
        events = AuditRepository(s).list(action="user.created")
        assert events[0].details == {"role": "admin"} and events[0].entity_id == "alice"
    with pytest.raises(IntegrityError):
        with db.session() as s:
            UserRepository(s).create("alice", "hash", Role.VIEWER, NOW)


def test_bar_coverage(db, calendar):
    _store(
        db, calendar, synthetic_daily_bars("AAPL", date(2024, 7, 1), date(2024, 7, 10), calendar)
    )
    with db.session() as s:
        cov = BarRepository(s).coverage()
        assert cov[0]["symbol"] == "AAPL" and cov[0]["bars"] == 7
        assert s.scalars(select(PriceBar.provider).distinct()).all() == ["fake"]
