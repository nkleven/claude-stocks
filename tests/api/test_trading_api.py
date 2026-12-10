"""Trading endpoints against the simulated broker (SYNTHETIC bars): roles,
confirmations, records, reports, the live gate and broker errors."""

from __future__ import annotations

from datetime import timedelta
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from backend.api.app import create_app
from backend.brokerages.simulated import SimulatedBroker
from backend.container import AppContainer
from backend.core.clock import FixedClock
from backend.core.config import DEFAULT_TRADING_CONFIG, load_settings, load_trading_config
from backend.core.enums import Role
from backend.core.errors import BrokerAuthError
from backend.core.jobs import JobManager
from backend.core.security import hash_password
from backend.data.providers.registry import ProviderRegistry
from backend.database.models import PaperResetRequest, PaperRun
from backend.database.repositories.system import UserRepository
from tests.api.conftest import JWT, PASSWORDS, token
from tests.fixtures import random_walk_frame, start_for, store_frame
from tests.fixtures.trading import LAST_SESSION, NOW, FakeSignals, Prices, sig

T = "/api/v1/trading"
CONFIRM = {"confirm": True}


def build(db, calendar, cache, *, broker_factory=None, regime=False):
    clock = FixedClock(NOW)
    closes = {}
    for i, symbol in enumerate(("AAA", "BBB")):
        frame = random_walk_frame(
            calendar, 120, seed=i + 3, start=start_for(calendar, LAST_SESSION, 120)
        )
        store_frame(db, symbol, frame, NOW)
        closes[symbol] = float(frame["close"].iloc[-1])
    prices = Prices(closes)
    broker = (
        broker_factory(clock, calendar, prices)
        if broker_factory
        else SimulatedBroker(clock=clock, calendar=calendar, price_of=prices)
    )
    settings = load_settings(
        _env_file=None,
        database_url=db.url,
        redis_url=None,
        jwt_secret=JWT,
        environment="test",
        broker="simulated" if broker is not None else "none",
    )
    trading = load_trading_config(DEFAULT_TRADING_CONFIG)
    trading = trading.model_copy(
        update={
            "config": trading.config.model_copy(
                update={
                    "universe": trading.config.universe.model_copy(
                        update={"symbols": ["AAA", "BBB"]}
                    )
                }
            )
        }
    )
    if not regime:
        # These tests exercise execution, not the regime policy: no index data is
        # stored, which (correctly) makes the regime unknown and blocks entries.
        cfg = trading.config.model_copy(
            update={"regime": trading.config.regime.model_copy(update={"enabled": False})}
        )
        trading = trading.model_copy(update={"config": cfg})
    c = AppContainer.build(
        settings,
        trading=trading,
        clock=clock,
        db=db,
        cache=cache,
        registry=ProviderRegistry({}, {}),
        jobs=JobManager(cache, clock, inline=True),
        broker=broker,
        configure_logs=False,
    )
    if c.trader is not None:
        c.trader.signals = FakeSignals([sig(calendar, closes, "AAA")])
        c.trader.sleep = lambda s: clock.advance(timedelta(seconds=s))
    with db.session() as s:
        for role in Role:
            UserRepository(s).create(
                role.value, hash_password(PASSWORDS[role.value]), role, clock.now()
            )
    return c, clock, prices, closes


@pytest.fixture
def sim(db, calendar, cache):
    c, clock, prices, closes = build(db, calendar, cache)
    with TestClient(create_app(c)) as client:
        yield client, c, clock, prices, closes


def test_without_a_broker_reads_work_and_actions_conflict(client):
    viewer, trader = token(client, "viewer"), token(client, "trader")
    r = client.get(f"{T}/status", headers=viewer)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["broker"] == "none" and body["broker_configured"] is False
    assert body["open_orders"] == 0 and body["live_orders_allowed"] is False
    assert "Nothing here is investment advice" in body["note"]
    assert client.get(f"{T}/account", headers=viewer).status_code == 409
    assert client.post(f"{T}/reconcile", headers=trader).status_code == 409
    assert client.post(f"{T}/cycle", json=CONFIRM, headers=trader).status_code == 409
    assert client.get(f"{T}/orders", headers=viewer).json() == []
    assert client.get(f"{T}/status").status_code == 401


def test_paper_reset_api_requires_admin_typed_confirmation_and_preserves_history(sim):
    client, c, *_ = sim
    admin, trader, viewer = (token(client, role) for role in ("admin", "trader", "viewer"))
    assert client.post(f"{T}/cycle", json=CONFIRM, headers=trader).json()["submitted"] == 1
    payload = {
        "operation_id": str(uuid4()),
        "expected_run_id": 0,
        "label": "New paper experiment",
        "reason": "Restart the separately measured validation program",
        "confirmation": "RESET PAPER ACCOUNT",
    }
    for headers in (viewer, trader):
        assert client.get("/api/v1/paper-runs", headers=headers).status_code == 200
        assert (
            client.post("/api/v1/paper-runs/reset", json=payload, headers=headers).status_code
            == 403
        )
    assert client.post("/api/v1/paper-runs/reset", json=payload).status_code == 401
    invalid = client.post(
        "/api/v1/paper-runs/reset",
        headers=admin,
        json={**payload, "confirmation": "yes"},
    )
    assert invalid.status_code == 422
    assert c.broker.get_positions()
    with c.db.session() as s:
        assert s.scalar(select(func.count()).select_from(PaperResetRequest)) == 0
    reset = client.post("/api/v1/paper-runs/reset", headers=admin, json=payload)
    assert reset.status_code == 200, reset.text
    state = client.get("/api/v1/paper-runs", headers=viewer).json()
    assert state["pending"] is None and len(state["runs"]) == 2
    assert state["active"]["label"] == payload["label"]
    old = next(row for row in state["runs"] if row["ended_at"])
    assert client.get(f"{T}/trades", headers=viewer).json() == []
    archived = client.get(f"{T}/trades?paper_run_id={old['id']}", headers=viewer).json()
    assert archived and archived[0]["paper_run_id"] == old["id"]
    assert archived[0]["exit_reason"] == "paper_reset"
    assert client.get(f"{T}/performance", headers=viewer).json()["strategies"] == []
    assert (
        client.post("/api/v1/paper-runs/reset", headers=admin, json=payload).json() == reset.json()
    )
    assert client.get("/api/v1/autopilot", headers=viewer).json()["state"] == "paused"


def test_paper_reset_refuses_a_valid_live_configuration_before_any_mutation(sim):
    from backend.core.config import LIVE_TRADING_CONFIRMATION_PHRASE
    from backend.core.errors import RiskControlStateError
    from backend.execution.paper_reset import PaperAccountReset

    client, c, *_ = sim
    admin = token(client, "admin")
    c.settings = load_settings(
        _env_file=None,
        environment="test",
        database_url=c.db.url,
        redis_url=None,
        jwt_secret=JWT,
        broker="alpaca",
        trading_mode="live",
        live_trading_enabled=True,
        live_trading_confirmation=LIVE_TRADING_CONFIRMATION_PHRASE,
        alpaca_live_api_key_id="synthetic-live-test-id",
        alpaca_live_api_secret_key="synthetic-live-test-secret",
    )
    payload = {
        "operation_id": str(uuid4()),
        "expected_run_id": 0,
        "label": "Must not start",
        "reason": "Live must refuse paper automation",
        "confirmation": "RESET PAPER ACCOUNT",
    }
    assert client.post("/api/v1/paper-runs/reset", headers=admin, json=payload).status_code == 403
    c.trader.live_gate.settings = c.settings
    with pytest.raises(RiskControlStateError, match=r"only.*paper"):
        PaperAccountReset(c.trader, c.reports).run(**payload, actor="admin")
    c.risk.account_mode = "live"
    with c.db.session() as s:
        with pytest.raises(RiskControlStateError, match="paper-only"):
            c.risk.reset_paper_run(
                s, broker="alpaca", snapshot_id=1, actor="admin", reason="No mutation"
            )
        assert s.scalar(select(func.count()).select_from(PaperRun)) == 0
        assert s.scalar(select(func.count()).select_from(PaperResetRequest)) == 0


def test_unknown_regime_blocks_entries_through_a_full_cycle(db, calendar, cache):
    """No index data is stored, so the regime is unknown: the risk engine refuses
    the entry with the market_regime check and nothing is sent to the broker."""
    c, *_ = build(db, calendar, cache, regime=True)
    with TestClient(create_app(c)) as client:
        trader, viewer = token(client, "trader"), token(client, "viewer")
        cycle = client.post(f"{T}/cycle", json=CONFIRM, headers=trader).json()
        assert cycle["submitted"] == 0 and cycle["rejected"] == 1
        assert cycle["regime"]["regime"] == "unknown"
        assert cycle["regime"]["allow_new_entries"] is False
        assert "market_regime" in cycle["proposals"][0]["reason"] or any(
            "regime" in str(v) for v in cycle["proposals"][0].values()
        )
        assert client.get(f"{T}/orders", headers=viewer).json() == []


def test_a_cycle_through_the_api(sim):
    client, _, clock, prices, closes = sim
    viewer, trader = token(client, "viewer"), token(client, "trader")
    assert client.post(f"{T}/cycle", json=CONFIRM, headers=viewer).status_code == 403
    assert client.post(f"{T}/cycle", json={}, headers=trader).status_code == 422
    assert client.post(f"{T}/cycle", json={"confirm": False}, headers=trader).status_code == 422

    r = client.post(f"{T}/cycle", json=CONFIRM, headers=trader)
    assert r.status_code == 200, r.text
    cycle = r.json()
    assert cycle["submitted"] == 1 and cycle["status"] == "succeeded" and cycle["mode"] == "paper"
    again = client.post(f"{T}/cycle", json=CONFIRM, headers=trader).json()
    assert again["submitted"] == 0  # the same slot sends nothing twice

    orders = client.get(f"{T}/orders", headers=viewer).json()
    assert {o["leg"] for o in orders} == {"entry", "stop_loss", "take_profit"}
    entry = next(o for o in orders if o["leg"] == "entry")
    assert entry["status"] == "filled" and entry["order_class"] == "bracket"
    detail = client.get(f"{T}/orders/{entry['id']}", headers=viewer).json()
    assert {leg["leg"] for leg in detail["legs"]} == {"stop_loss", "take_profit"}
    assert client.get(f"{T}/orders?leg=entry", headers=viewer).json()[0]["id"] == entry["id"]
    assert client.get(f"{T}/orders?status=bogus", headers=viewer).status_code == 422
    assert client.get(f"{T}/orders/999999", headers=viewer).status_code == 404

    trades = client.get(f"{T}/trades?status=open", headers=viewer).json()
    assert len(trades) == 1 and trades[0]["symbol"] == "AAA"
    trade = client.get(f"{T}/trades/{trades[0]['id']}", headers=viewer).json()
    assert {o["leg"] for o in trade["orders"]} == {"entry", "stop_loss", "take_profit"}

    account = client.get(f"{T}/account", headers=viewer).json()
    assert account["paper"] is True and account["broker"] == "simulated"
    assert account["account"]["account_id"].startswith("****")
    assert [p["symbol"] for p in account["positions"]] == ["AAA"]

    status = client.get(f"{T}/status", headers=viewer).json()
    assert status["broker_configured"] and status["broker_paper"] is True
    assert status["open_trades"] == 1 and status["latest_cycle"]["kind"] == "trading_cycle"

    # A stop-out shows up after a reconciliation.
    assert client.post(f"{T}/reconcile", headers=viewer).status_code == 403
    prices["AAA"] = closes["AAA"] * 0.95
    clock.advance(timedelta(minutes=5))
    rec = client.post(f"{T}/reconcile", headers=trader).json()
    assert rec["status"] == "ok" and rec["trades_closed"] == 1
    closed = client.get(f"{T}/trades?status=closed", headers=viewer).json()
    assert closed[0]["exit_reason"] == "stop_loss" and closed[0]["realized_pnl"] < 0

    recs = client.get(f"{T}/reconciliations", headers=viewer).json()
    assert recs and "account" not in recs[0]
    full = client.get(f"{T}/reconciliations/{recs[0]['id']}", headers=viewer).json()
    assert full["account"]["account_id"].startswith("****") and "discrepancies" in full
    runs = client.get(f"{T}/worker-runs?kind=trading_cycle", headers=viewer).json()
    assert len(runs) == 2 and all(r["triggered_by"] == "trader" for r in runs)
    # Every worker job kind can be filtered, including weekly model maintenance.
    maintenance = client.get(f"{T}/worker-runs?kind=model_maintenance", headers=viewer)
    assert maintenance.status_code == 200 and maintenance.json() == []


def test_daily_reports(sim):
    client, *_ = sim
    viewer, trader = token(client, "viewer"), token(client, "trader")
    client.post(f"{T}/cycle", json=CONFIRM, headers=trader)
    day = "2024-07-10"
    assert client.get(f"{T}/reports/{day}", headers=viewer).status_code == 404
    assert client.post(f"{T}/reports/{day}", headers=viewer).status_code == 403
    assert client.post(f"{T}/reports/2024-07-11", headers=trader).status_code == 400  # future
    r = client.post(f"{T}/reports/{day}", headers=trader)
    assert r.status_code == 200 and r.json()["orders"]["total"] >= 1
    assert client.get(f"{T}/reports/{day}", headers=viewer).json()["session_date"] == day
    assert client.get(f"{T}/reports", headers=viewer).json()[0]["session_date"] == day
    week = client.get(f"{T}/reports/period/weekly?on={day}", headers=viewer)
    assert week.status_code == 200 and week.json()["start_date"] == "2024-07-08"
    assert week.json()["orders"]["total"] >= 1 and week.json()["mode"] == "paper"
    month = client.get(f"{T}/reports/period/monthly", headers=viewer).json()
    assert month["start_date"] == "2024-07-01"
    assert client.get(f"{T}/reports/period/daily", headers=viewer).status_code == 422
    assert client.get(f"{T}/reports/period/weekly").status_code == 401


def test_live_gate_endpoints(sim):
    client, *_ = sim
    viewer, trader, admin = (token(client, u) for u in ("viewer", "trader", "admin"))
    status = client.get(f"{T}/live/status", headers=viewer).json()
    assert status["live_orders_allowed"] is False
    assert "TRADING_MODE is not live" in status["blocking"]
    assert status["track_record"]["meets_minimums"] is False

    body = {"reason": "reviewed the paper record", "confirm": True}
    assert client.post(f"{T}/live/authorize", json=body, headers=trader).status_code == 403
    no_confirm = {"reason": "reviewed the paper record"}
    assert client.post(f"{T}/live/authorize", json=no_confirm, headers=admin).status_code == 422
    r = client.post(f"{T}/live/authorize", json=body, headers=admin)
    assert r.status_code == 409 and "does not meet the minimums" in r.json()["detail"]
    r = client.post(f"{T}/live/revoke", json={"reason": "stop"}, headers=trader)
    assert r.status_code == 409 and "no active" in r.json()["detail"]
    assert (
        client.post(f"{T}/live/revoke", json={"reason": "stop"}, headers=viewer).status_code == 403
    )


class RefusingBroker(SimulatedBroker):
    def get_account(self):
        raise BrokerAuthError("alpaca", "the broker refused the credentials ALPACASECRET123456")


def test_broker_errors_are_a_bad_gateway(db, calendar, cache):
    c, *_ = build(
        db,
        calendar,
        cache,
        broker_factory=lambda clock, cal, prices: RefusingBroker(
            clock=clock, calendar=cal, price_of=prices
        ),
    )
    with TestClient(create_app(c)) as client:
        r = client.get(f"{T}/account", headers=token(client, "viewer"))
    assert r.status_code == 502
    assert "refused" in r.json()["detail"]


def test_report_dates_must_be_valid(sim):
    client, *_ = sim
    trader = token(client, "trader")
    assert client.post(f"{T}/reports/not-a-date", headers=trader).status_code == 422
    assert client.get(f"{T}/reports/2024-13-01", headers=trader).status_code == 422


def test_notification_endpoints(client):
    viewer, admin = token(client, "viewer"), token(client, "admin")
    st = client.get("/api/v1/notifications/status", headers=viewer).json()
    assert st["channels"] == ["log"] and st["email_configured"] is False
    assert client.post("/api/v1/notifications/test", headers=viewer).status_code == 403
    r = client.post("/api/v1/notifications/test", headers=admin)
    assert r.status_code == 201
    assert r.json()["status"] == "skipped" and "no delivery channel" in r.json()["reason"]
    listed = client.get("/api/v1/notifications?kind=test", headers=viewer).json()
    assert [n["id"] for n in listed] == [r.json()["id"]]
    assert client.get("/api/v1/notifications?kind=bogus", headers=viewer).status_code == 422
    assert client.get("/api/v1/notifications").status_code == 401


def test_performance_and_equity(sim):
    client, _, clock, prices, closes = sim
    trader, viewer = token(client, "trader"), token(client, "viewer")
    assert client.get(f"{T}/performance", headers=viewer).json()["strategies"] == []
    client.post(f"{T}/cycle", json=CONFIRM, headers=trader)
    prices["AAA"] = closes["AAA"] * 0.95
    clock.advance(timedelta(minutes=5))
    client.post(f"{T}/reconcile", headers=trader)
    perf = client.get(f"{T}/performance", headers=viewer).json()
    (s1,) = perf["strategies"]
    assert (s1["strategy"], s1["closed"], s1["losers"], s1["winners"]) == ("s1", 1, 1, 0)
    assert s1["win_rate"] == 0.0 and s1["realized_pnl"] < 0
    assert s1["exit_reasons"] == {"stop_loss": 1} and "Small samples" in perf["note"]
    curve = client.get(f"{T}/equity?days=5", headers=viewer).json()
    assert len(curve) >= 3 and curve[0]["ts"] <= curve[-1]["ts"]
    assert curve[-1]["equity"] < curve[0]["equity"]
    assert client.get(f"{T}/equity?days=0", headers=viewer).status_code == 422
