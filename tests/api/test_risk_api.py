"""Risk-control endpoints: roles, confirmations, conflicts and stored decisions."""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from tests.api.conftest import token
from tests.fixtures import random_walk_frame, start_for, store_frame

STATUS = "/api/v1/risk/status"
ON = "/api/v1/risk/kill-switch/activate"
OFF = "/api/v1/risk/kill-switch/deactivate"
RESET = "/api/v1/risk/halt/reset"
EVALUATE = "/api/v1/risk/evaluate"
DECISIONS = "/api/v1/risk/decisions"


def test_status_needs_a_login(client):
    assert client.get(STATUS).status_code == 401
    r = client.get(STATUS, headers=token(client, "viewer"))
    assert r.status_code == 200
    body = r.json()
    assert body["kill_switch"] is False and body["halted"] is False
    assert body["trading_allowed"] is True and body["account"] is None
    assert body["limits"]["max_risk_per_trade_pct"] == 0.005


def test_kill_switch_roles_and_confirmation(client):
    viewer, trader, admin = (token(client, u) for u in ("viewer", "trader", "admin"))
    assert client.post(ON, json={"reason": "test"}, headers=viewer).status_code == 403
    assert client.post(ON, json={}, headers=trader).status_code == 422  # reason required
    r = client.post(ON, json={"reason": "broker outage"}, headers=trader)
    assert r.status_code == 200 and r.json()["kill_switch"] is True
    assert r.json()["kill_switch_by"] == "trader" and r.json()["changed"] is True

    confirmed = {"reason": "broker back", "confirm": True}
    assert client.post(OFF, json=confirmed, headers=trader).status_code == 403  # admin only
    assert client.post(OFF, json={"reason": "broker back"}, headers=admin).status_code == 422
    unconfirmed = {"reason": "broker back", "confirm": False}
    assert client.post(OFF, json=unconfirmed, headers=admin).status_code == 422
    r = client.post(OFF, json=confirmed, headers=admin)
    assert r.status_code == 200 and r.json()["kill_switch"] is False
    r = client.post(OFF, json=confirmed, headers=admin)
    assert r.status_code == 409 and "not active" in r.json()["detail"]


def test_halt_reset(client, container, calendar):
    admin = token(client, "admin")
    confirmed = {"reason": "reviewed the loss", "confirm": True}
    r = client.post(RESET, json=confirmed, headers=admin)
    assert r.status_code == 409 and "not halted" in r.json()["detail"]

    close = calendar.session(date(2024, 7, 9)).close
    container.risk.record_account_snapshot(
        equity=100_000, cash=100_000, buying_power=100_000, source="test", ts=close
    )
    container.risk.record_account_snapshot(
        equity=97_000,
        cash=97_000,
        buying_power=97_000,
        source="test",
        ts=close + timedelta(days=1),
    )
    st = client.get(STATUS, headers=token(client, "viewer")).json()
    assert st["halted"] is True and st["halt_reason"] == "daily_loss"
    assert st["account"]["daily_loss_pct"] == pytest.approx(0.03)
    assert st["trading_allowed"] is False and st["exits_allowed"] is True

    assert client.post(RESET, json=confirmed, headers=token(client, "trader")).status_code == 403
    r = client.post(RESET, json=confirmed, headers=admin)
    assert r.status_code == 200 and r.json()["halted"] is False
    assert r.json()["last_reset_by"] == "admin"
    assert r.json()["daily_reference_equity"] == 97_000


@pytest.fixture
def bars(db, calendar, clock):
    start = start_for(calendar, date(2024, 7, 10), 120)
    frame = random_walk_frame(calendar, 120, seed=3, start=start)
    frame["volume"] *= 40
    store_frame(db, "AAPL", frame, clock.now())
    return float(frame["close"].iloc[-1])


def request(price: float, **proposal) -> dict:
    return {
        "proposal": {
            "symbol": "AAPL",
            "side": "buy",
            "intent": "open",
            "stop": round(price * 0.95, 2),
            **proposal,
        },
        "portfolio": {"equity": 100_000, "cash": 100_000},
    }


def test_dry_run_is_stored_and_readable(client, bars):
    trader, viewer = token(client, "trader"), token(client, "viewer")
    assert client.post(EVALUATE, json=request(bars), headers=viewer).status_code == 403
    r = client.post(EVALUATE, json=request(bars, idempotency_key="dry-1"), headers=trader)
    assert r.status_code == 201, r.text
    out = r.json()
    # The clock fixture is 18:00 ET: after the trading window.
    assert out["approved"] is False and out["approved_qty"] == 0
    assert "market_hours" in out["failed"] and out["mode"] == "dry_run"
    assert out["market_price"] == pytest.approx(bars)
    checks = {c["name"]: c for c in out["checks"]}
    assert checks["data_freshness"]["passed"] is True
    assert checks["stop_loss"]["passed"] is True
    assert out["actor"] == "trader"

    again = client.post(EVALUATE, json=request(bars, idempotency_key="dry-1"), headers=trader)
    assert again.status_code == 409

    listed = client.get(DECISIONS, params={"symbol": "aapl"}, headers=viewer).json()
    assert [d["id"] for d in listed] == [out["id"]] and "checks" not in listed[0]
    assert client.get(DECISIONS, params={"approved": True}, headers=viewer).json() == []
    detail = client.get(f"{DECISIONS}/{out['id']}", headers=viewer)
    assert detail.status_code == 200 and detail.json()["checks"] == out["checks"]
    assert client.get(f"{DECISIONS}/999999", headers=viewer).status_code == 404
    assert client.get(DECISIONS, params={"mode": "bogus"}, headers=viewer).status_code == 422


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ({"proposal": {"symbol": "NOT A TICKER", "side": "buy", "intent": "open"}}, 400),
        ({"proposal": {"symbol": "AAPL", "side": "hold", "intent": "open"}}, 422),
        ({"proposal": {"symbol": "AAPL", "side": "buy", "intent": "open", "qty": 5}}, 422),
        ({"portfolio": {"equity": 1, "cash": 1, "leverage": 4}}, 422),
        ({"portfolio": {"equity": 1, "cash": 1, "buying_power": -5}}, 422),
    ],
)
def test_dry_run_validation(client, bars, change, code):
    body = {**request(bars), **change}
    r = client.post(EVALUATE, json=body, headers=token(client, "trader"))
    assert r.status_code == code, r.text


def test_no_endpoint_changes_limits(client):
    """The API offers no way to change a risk limit (they live in the frozen config)."""
    paths = set(client.app.openapi()["paths"])
    risk_paths = sorted(p for p in paths if p.startswith("/api/v1/risk"))
    assert risk_paths == [
        "/api/v1/risk/decisions",
        "/api/v1/risk/decisions/{decision_id}",
        "/api/v1/risk/evaluate",
        "/api/v1/risk/halt/reset",
        "/api/v1/risk/kill-switch/activate",
        "/api/v1/risk/kill-switch/deactivate",
        "/api/v1/risk/status",
    ]
    admin = token(client, "admin")
    for method in ("put", "patch"):
        r = getattr(client, method)(
            "/api/v1/risk/limits", json={"max_daily_loss_pct": 0.5}, headers=admin
        )
        assert r.status_code in (404, 405)
