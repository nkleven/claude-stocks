"""Actual scan-to-API and worker integration using explicitly SYNTHETIC market data."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import numpy as np
import pytest
from sqlalchemy import func, select

from backend.brokerages.simulated import SimulatedBroker
from backend.container import AppContainer
from backend.core.enums import Adjustment, Timeframe
from backend.core.leader import LeaderLock
from backend.data.models import Bar, EarningsRecord, InstrumentInfo, UniverseAsset
from backend.database.models import Notification, Order
from backend.execution.autopilot import AutopilotService
from backend.execution.worker import TradingWorker
from tests.api.conftest import token
from tests.fixtures import frame_from_closes, start_for


def prepare_market(container, provider, client):
    day = container.clock.now().date()
    calendar = container.calendar
    names = ["AAPL", "MSFT", "AMZN"]
    references = container.trading.config.universe.all_symbols()
    n = 600
    for symbol in references:
        pattern = [0.014, -0.008] if symbol in names else [0.007, -0.006]
        closes = 50 * np.exp(np.cumsum(np.resize(pattern, n)))
        frame = frame_from_closes(
            closes,
            calendar,
            start=start_for(calendar, day, n),
            volumes=[2_000_000] * (n - 2) + [2_400_000, 2_400_000],
        )
        provider.bars[symbol] = [
            Bar(
                symbol=symbol,
                timeframe=Timeframe.DAY_1,
                ts=ts.to_pydatetime(),
                open=float(row.open),
                high=float(row.high),
                low=float(row.low),
                close=float(row.close),
                volume=float(row.volume),
                provider="synthetic-workflow",
                adjustment=Adjustment.ALL,
            )
            for ts, row in frame.iterrows()
        ]
    provider.list_assets = lambda: [
        UniverseAsset(
            InstrumentInfo(
                symbol,
                "synthetic-workflow",
                name=f"Synthetic {symbol}",
                exchange="NASDAQ",
                instrument_type="CS",
            ),
            tradable=True,
            halted=False,
        )
        for symbol in names
    ]
    admin = token(client, "admin")
    cfg = client.get("/api/v1/scanner/config", headers=admin).json()
    cfg.update(universe_source="provider", refresh_market_data=True)
    configured = client.put("/api/v1/scanner/config", headers=admin, json=cfg)
    assert configured.status_code == 200
    return names


def test_real_engine_ingestion_ranking_api_dashboard_contract_and_no_orders(
    client, container, provider
):
    names = prepare_market(container, provider, client)
    trader = token(client, "trader")
    result = client.post("/api/v1/scanner/run", headers=trader)
    assert result.status_code == 200, result.text
    scan = result.json()
    assert scan["status"] == "succeeded", scan
    assert scan["synthetic_data"] is True
    assert 0 < scan["candidate_count"] <= 3
    assert {c["symbol"] for c in scan["candidates"]} <= set(names)
    assert scan["audit"]["statistics"]["evaluated"] == 3
    assert scan["audit"]["universe"]["ingestion"]["status"] == "succeeded"
    viewer = token(client, "viewer")
    assert client.get("/api/v1/scanner/status", headers=viewer).json()["data_freshness"] == (
        "completed_session"
    )
    assert client.get("/api/v1/scanner/latest", headers=viewer).json()["id"] == scan["id"]
    for candidate in scan["candidates"]:
        detail = client.get(
            f"/api/v1/scanner/candidates/{candidate['symbol']}?run_id={scan['id']}",
            headers=viewer,
        ).json()
        assert detail["risk"]["eligible"] and detail["risk"]["shares"] > 0
        assert detail["risk"]["execution_approved"] is False
        assert sum(c["points"] for c in detail["scoring"].values()) == pytest.approx(
            detail["score"]
        )
        assert {signal["strategy"] for signal in detail["signals"]} == {
            "momentum",
            "breakout",
            "trend_following",
        }
        assert detail["chart"] and detail["history"][0]["run_id"] == scan["id"]
    assert container.scanner.replay(scan["id"])["verified"]
    with container.db.session() as s:
        assert s.scalar(select(func.count()).select_from(Order)) == 0
        notifications_before = s.scalar(select(func.count()).select_from(Notification))
    duplicate = client.post("/api/v1/scanner/run", headers=trader).json()
    assert duplicate["id"] == scan["id"]
    with container.db.session() as s:
        assert s.scalar(select(func.count()).select_from(Notification)) == notifications_before


def test_scheduled_completed_session_and_manual_request_share_persisted_scan(
    client, container, provider
):
    prepare_market(container, provider, client)
    container.clock.set(datetime(2024, 7, 10, 21, 5, tzinfo=UTC))
    # This stub has no brokerage interface: any attempted execution fails the test.
    trading = SimpleNamespace(
        mode="paper",
        autopilot=AutopilotService(
            container.db, container.trading, container.clock, container.calendar, "paper"
        ),
        slot=lambda now: None,
        reconcile=lambda actor: SimpleNamespace(id=1, status="succeeded"),
    )
    worker = TradingWorker(
        db=container.db,
        trading_config=container.trading,
        clock=container.clock,
        calendar=container.calendar,
        trading=trading,
        ingestion=container.ingestion,
        reporter=container.reports,
        leader=LeaderLock(container.cache),
        scanner=container.scanner,
        regime=container.regime,
        events=container.notifications,
    )
    jobs = worker.tick()
    analysis = next(j for j in jobs if j["job"] == "market_analysis")
    assert analysis["status"] == "succeeded", jobs
    latest = container.scanner.latest()
    assert latest["session_date"].isoformat() == "2024-07-10"
    assert latest["status"] == "succeeded" and latest["candidates"]
    assert (
        client.post("/api/v1/scanner/run", headers=token(client, "trader")).json()["id"]
        == latest["id"]
    )
    assert not any(job["job"] == "market_analysis" for job in worker.tick())
    container.clock.set(datetime(2024, 7, 11, 21, 5, tzinfo=UTC))
    assert container.scanner.status()["data_freshness"] == "stale"
    with container.db.session() as s:
        assert s.scalar(select(func.count()).select_from(Order)) == 0


def test_next_session_executes_real_signals_from_frozen_scanner_evidence(
    client, container, provider
):
    prepare_market(container, provider, client)
    scan = container.scanner.run()
    assert scan["status"] == "succeeded" and scan["candidates"]
    next_day = container.calendar.next_session(scan["session_date"])
    container.clock.set(container.calendar.session(next_day).open + timedelta(minutes=30))
    config = container.trading.config
    trading = container.trading.model_copy(
        update={
            "config": config.model_copy(
                update={
                    "autopilot": config.autopilot.model_copy(update={"universe_mode": "scanner"}),
                    "execution": config.execution.model_copy(update={"use_quotes": False}),
                }
            )
        }
    )
    prices = {candidate["symbol"]: candidate["price"] for candidate in scan["candidates"]}
    broker = SimulatedBroker(
        clock=container.clock, calendar=container.calendar, price_of=prices.get
    )
    app = AppContainer.build(
        settings=container.settings,
        trading=trading,
        clock=container.clock,
        db=container.db,
        cache=container.cache,
        registry=container.registry,
        jobs=container.jobs,
        broker=broker,
        configure_logs=False,
    )
    result = app.trader.run_cycle()
    assert result.count("submitted") > 0, result.summary()
    with container.db.session() as s:
        orders = list(s.scalars(select(Order)))
        assert orders and {order.symbol for order in orders} <= set(prices)
        assert all(
            order.watchlist_id == result.watchlist["id"] and order.scanner_candidate_id
            for order in orders
        )
        assert all(
            order.details["approval"]["decision_id"] == order.decision_id
            for order in orders
            if order.leg == "entry"
        )


@pytest.mark.parametrize("historical_cutoff", [False, True])
def test_newly_ingested_events_use_current_decision_time_but_not_historical_cutoff(
    client, container, provider, monkeypatch, historical_cutoff
):
    prepare_market(container, provider, client)
    started = container.clock.now()
    report_date = container.calendar.last_completed_session(started)
    for _ in range(5):
        report_date = container.calendar.next_session(report_date)
    provider.earnings = [EarningsRecord("AAPL", "synthetic-workflow", report_date=report_date)]
    prepare = container.scanner.universe_service.prepare

    def slow_prepare(as_of, config):
        container.clock.set(started + timedelta(minutes=5))
        return prepare(as_of, config)

    monkeypatch.setattr(container.scanner.universe_service, "prepare", slow_prepare)
    scan = container.scanner.run(as_of=started if historical_cutoff else None)
    candidate = next(c for c in scan["candidates"] if c["symbol"] == "AAPL")
    if historical_cutoff:
        assert candidate["earnings"]["next_report_date"] is None
        assert scan["as_of"] == started
    else:
        assert candidate["earnings"]["next_report_date"] == report_date.isoformat()
        assert candidate["earnings"]["sessions_until"] == 5
        assert scan["as_of"] == container.clock.now()
