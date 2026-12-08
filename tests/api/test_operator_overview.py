"""Synthetic, stored-only control center: account isolation and honest missing evidence."""

from datetime import UTC, date, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, func, select

from backend.api.app import create_app
from backend.core.enums import TradingMode
from backend.database.models import (
    AccountSnapshot,
    AuditEvent,
    Order,
    PaperRun,
    PriceBar,
    Trade,
    WorkerRun,
)
from backend.database.repositories.paper_runs import rollover
from backend.execution.overview import OperatorOverview
from tests.api.conftest import token
from tests.api.test_trading_api import build
from tests.fixtures import frame_from_closes, store_frame

PATH = "/api/v1/autopilot/overview"


@pytest.fixture
def dashboard(db, calendar, cache):
    c, clock, prices, _ = build(db, calendar, cache)
    with db.session() as s:
        rollover(
            s,
            broker="simulated",
            expected_run_id=0,
            label="Synthetic control-center test",
            actor="admin",
            reason="Test isolated operator evidence only.",
            now=clock.now() - timedelta(hours=2),
        )
    with TestClient(create_app(c)) as client:
        yield client, c, clock, prices
    c.jobs.shutdown()
    c.registry.close()
    c.broker.close()


def test_overview_explains_real_risk_approved_fills_without_reading_the_broker(
    dashboard, monkeypatch
):
    client, c, _, prices = dashboard
    trader, viewer = token(client, "trader"), token(client, "viewer")
    response = client.post("/api/v1/trading/cycle", headers=trader, json={"confirm": True})
    assert response.status_code == 200 and response.json()["submitted"] == 1, response.text
    assert client.post("/api/v1/trading/reconcile", headers=trader).status_code == 200

    def forbidden(*args, **kwargs):
        raise AssertionError("The home overview must read stored evidence only.")

    monkeypatch.setattr(c.broker, "get_account", forbidden)
    monkeypatch.setattr(c.broker, "get_positions", forbidden)
    with c.db.session() as s:
        before = s.scalar(select(func.count()).select_from(AuditEvent))
    response = client.get(PATH, headers=viewer)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["account"]["positions"] == 1
    with c.db.session() as s:
        trade = s.scalar(select(Trade).where(Trade.status == "open"))
        stop = s.scalar(select(Order).where(Order.leg == "stop_loss"))
        expected_risk = trade.qty * (prices["AAA"] - stop.stop_price)
    assert body["account"]["open_risk"] == pytest.approx(expected_risk)
    assert body["account"]["unknown_risk_symbols"] == []
    fill = next(item for item in body["activity"] if item["kind"] == "fill")
    assert "Bought" in fill["text"] and "AAA" in fill["text"]
    assert "risk decision #" in fill["text"] and "approved" in fill["text"]
    assert "Planned stop" in fill["text"] and "Target" in fill["text"]
    assert not body["validation"]["counts_for_validation"]
    with c.db.session() as s:
        assert s.scalar(select(func.count()).select_from(AuditEvent)) == before


def test_simulated_exits_have_reasons_but_do_not_advance_paper_validation(dashboard):
    client, c, _, prices = dashboard
    trader = token(client, "trader")
    assert (
        client.post("/api/v1/trading/cycle", headers=trader, json={"confirm": True}).status_code
        == 200
    )
    prices["AAA"] *= 0.8
    c.broker.process()
    assert client.post("/api/v1/trading/reconcile", headers=trader).status_code == 200
    with c.db.session() as s:
        assert (
            s.scalar(select(func.count()).select_from(Trade).where(Trade.status == "closed")) == 1
        )
    body = client.get(PATH, headers=trader).json()
    assert body["validation"]["closed_trades"] == 0
    assert body["validation"]["days"] == 0
    assert any("stop loss" in item["text"] for item in body["activity"])


def test_overview_is_authenticated_and_live_read_only(dashboard):
    client, c, *_ = dashboard
    assert client.get(PATH).status_code == 401
    viewer = token(client, "viewer")
    c.settings = c.settings.model_copy(update={"trading_mode": TradingMode.LIVE})
    body = client.get(PATH, headers=viewer).json()
    assert body["mode"] == "live"
    assert body["paper_run"] is None and body["account"] is None


def snapshot(run_id, at, equity, *, broker="alpaca", peak=None):
    return AccountSnapshot(
        ts=at,
        session_date=at.date(),
        mode="paper",
        paper_run_id=run_id,
        source=f"broker:{broker}",
        equity=equity,
        cash=equity,
        buying_power=equity,
        positions=0,
        gross_exposure=0,
        daily_reference_equity=100_000,
        peak_equity=peak or equity,
        recorded_by="synthetic-test",
        recorded_at=at,
    )


@pytest.mark.parametrize("missing", [False, True])
def test_benchmark_is_point_in_time_run_scoped_and_never_rebased_over_missing_history(
    container, db, calendar, missing
):
    first = datetime(2024, 7, 9, 15, tzinfo=UTC)
    last = container.clock.now()
    with db.session() as s:
        old = PaperRun(
            broker="alpaca",
            label="Archived synthetic run",
            is_legacy=False,
            started_at=first - timedelta(days=10),
            ended_at=first - timedelta(days=1),
            actor="admin",
            reason="Synthetic isolation fixture.",
        )
        current = PaperRun(
            broker="alpaca",
            label="Current synthetic run",
            is_legacy=False,
            started_at=first,
            actor="admin",
            reason="Synthetic isolation fixture.",
        )
        other = PaperRun(
            broker="simulated",
            label="Different synthetic broker",
            is_legacy=False,
            started_at=first,
            actor="admin",
            reason="Synthetic isolation fixture.",
        )
        s.add_all([old, current, other])
        s.flush()
        current_id = current.id
        s.add_all(
            [
                snapshot(old.id, first - timedelta(days=2), 900_000),
                snapshot(other.id, first, 500_000, broker="simulated"),
                snapshot(None, first, 800_000),
                snapshot(current.id, first, 100_000),
                snapshot(current.id, last, 105_000, peak=110_000),
                snapshot(current.id, last + timedelta(days=1), 200_000),
            ]
        )
    frame = frame_from_closes([100, 110, 130], calendar, start=date(2024, 7, 8))
    store_frame(db, "SPY", frame, last)
    if missing:
        with db.session() as s:
            s.execute(delete(PriceBar).where(PriceBar.ts == frame.index[0].to_pydatetime()))
    view = OperatorOverview(db, container.trading, container.clock, calendar, "paper", "alpaca")
    body = view.build()
    assert body["paper_run"]["id"] == current_id
    account = body["account"]
    assert account["equity"] == 105_000 and account["total_pnl"] == 5_000
    assert account["open_risk"] is None  # No broker reconciliation is invented from a balance.
    assert len(body["equity"]) == 2
    assert body["equity"][-1]["drawdown_pct"] == pytest.approx(5_000 / 110_000)
    if missing:
        assert account["spy_return_pct"] is None
        assert all(point["benchmark_equity"] is None for point in body["equity"])
    else:
        assert body["equity"][0]["benchmark_equity"] == 100_000
        assert body["equity"][-1]["benchmark_equity"] == 130_000
        assert account["spy_return_pct"] == pytest.approx(0.30)
        assert account["excess_return_pct"] == pytest.approx(-0.25)
    assert body["benchmark_synthetic"]


def test_timeline_preserves_retries_does_not_invent_success_and_respects_early_close(container):
    view = OperatorOverview(
        container.db, container.trading, container.clock, container.calendar, "paper", "alpaca"
    )
    at = datetime(2024, 11, 29, 19, tzinfo=UTC)  # 14:00 ET, after the 13:00 early close.
    slot = view.schedule.at(at.date(), "10:00")
    rows = [
        WorkerRun(kind="trading_cycle", slot=slot, status="failed", error="Synthetic outage"),
        WorkerRun(kind="trading_cycle", slot=slot, status="succeeded", error=None),
    ]
    timeline = view._timeline(at, rows, view.schedule.at(at.date(), "09:00"))
    retry = next(row for row in timeline if row["scheduled_at"] == slot)
    assert retry["status"] == "succeeded" and retry["failed_attempts"] == 1
    assert retry["attempts"] == 2
    cycles = [row for row in timeline if row["kind"] == "trading_cycle"]
    assert max(row["scheduled_at"] for row in cycles).hour == 18  # 13:00 EST.
    assert any(row["status"] == "missed" for row in cycles)
    holiday = datetime(2024, 11, 28, 19, tzinfo=UTC)
    assert view._timeline(holiday, [], holiday - timedelta(days=1)) == []


@pytest.mark.parametrize("qty,broker_status", [(9, "new"), (10, "pending_cancel")])
def test_incomplete_or_cancelling_stops_do_not_understate_open_position_risk(qty, broker_status):
    stop = Order(
        symbol="AAA",
        leg="stop_loss",
        status="submitted",
        broker_status=broker_status,
        broker_order_id="synthetic-stop",
        side="sell",
        qty=qty,
        filled_qty=0,
        stop_price=95,
    )
    positions = [{"symbol": "AAA", "qty": 10, "market_price": 100, "avg_entry_price": 90}]
    risk, unknown = OperatorOverview._open_risk(positions, [stop])
    assert risk == 1_000 and unknown == ["AAA"]


def test_uncertain_entry_submission_is_not_displayed_as_zero_risk():
    pending = Order(
        symbol="AAA",
        leg="entry",
        intent="open",
        status="unknown",
        qty=10,
        filled_qty=0,
    )
    risk, unknown = OperatorOverview._open_risk([], [pending])
    assert risk is None and unknown == ["AAA"]
