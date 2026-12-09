"""Operator evidence stays scoped, conservative and free of broker side effects."""

from datetime import timedelta

import pytest
from sqlalchemy import func, select

from backend.core.enums import TradingMode
from backend.database.models import AuditEvent, Order, PaperRun, RiskDecisionRecord
from backend.database.repositories.paper_runs import rollover
from backend.execution.operator_health import publish_worker_progress
from tests.api.conftest import token
from tests.api.test_operator_overview import dashboard as dashboard

BASE = "/api/v1/operator"


def _filled(dashboard):
    client, c, clock, prices = dashboard
    result = c.trader.run_cycle(triggered_by="system")
    assert result.summary()["submitted"] == 1
    c.trader.reconcile(triggered_by="system")
    return client, c, clock, prices


def test_positions_and_full_journal_chain_read_real_records_without_broker_calls(
    dashboard, monkeypatch
):
    client, c, clock, prices = _filled(dashboard)
    headers = token(client, "viewer")

    def forbidden(*args, **kwargs):
        raise AssertionError("An operator read must not contact the broker.")

    for method in ("get_account", "get_positions", "list_orders", "submit_order"):
        monkeypatch.setattr(c.broker, method, forbidden)
    with c.db.session() as s:
        before = s.scalar(select(func.count()).select_from(AuditEvent))
        decision = s.scalar(select(RiskDecisionRecord))
        checks, config, actor = decision.checks, decision.config_sha256, decision.actor
    positions = client.get(BASE + "/positions", headers=headers).json()
    position = positions["positions"][0]
    assert position["protection_verified"]
    assert position["stop"] is not None
    assert position["r_multiple"] == pytest.approx(
        (prices["AAA"] - position["entry_price"])
        / abs(position["entry_price"] - position["initial_stop"])
    )
    assert position["days_held"] == 0
    assert all(bar["ts"] <= clock.now().isoformat() for bar in position["bars"])
    journal = client.get(BASE + "/journal?symbol=aaa&status=open", headers=headers).json()
    assert len(journal["trades"]) == 1 and not journal["has_more"]
    trade_id = journal["trades"][0]["id"]
    response = client.get(f"{BASE}/journal/{trade_id}", headers=headers)
    assert response.status_code == 200, response.text
    detail = response.json()
    assert detail["risk_decisions"][0]["checks"] == checks
    assert detail["risk_decisions"][0]["config_sha256"] == config
    assert detail["risk_decisions"][0]["actor"] == actor
    assert detail["signal_reference"]
    assert {order["leg"] for order in detail["orders"]} >= {"entry", "stop_loss", "take_profit"}
    health = client.get(BASE + "/health", headers=headers).json()
    assert health["worker"]["status"] == "unknown"
    assert health["reconciliation"]["clean_rate"] == 1
    assert health["freshness"]
    with c.db.session() as s:
        assert s.scalar(select(func.count()).select_from(AuditEvent)) == before


@pytest.mark.parametrize("state", ["canceled", "pending_submit", "unknown"])
def test_position_never_calls_an_unconfirmed_stop_protected(dashboard, state):
    client, c, *_ = _filled(dashboard)
    with c.db.session() as s:
        stop = s.scalar(select(Order).where(Order.leg == "stop_loss"))
        stop.status = state
    body = client.get(BASE + "/positions", headers=token(client, "viewer")).json()
    position = body["positions"][0]
    assert not position["protection_verified"] and position["stop"] is None
    assert position["initial_stop"] is not None


def test_journal_archives_require_explicit_selection_and_dates_are_validated(dashboard):
    client, c, clock, _ = _filled(dashboard)
    headers = token(client, "viewer")
    first = client.get(BASE + "/journal", headers=headers).json()
    old_id, trade_id = first["paper_run"]["id"], first["trades"][0]["id"]
    with c.db.session() as s:
        rollover(
            s,
            broker="simulated",
            expected_run_id=old_id,
            label="Separate next test run",
            actor="admin",
            reason="Testing strict read isolation only.",
            now=clock.now(),
        )
        assert s.scalar(select(PaperRun.id).where(PaperRun.ended_at.is_(None))) != old_id
    current = client.get(BASE + "/journal", headers=headers).json()
    assert current["trades"] == [] and current["paper_run"]["id"] != old_id
    assert client.get(f"{BASE}/journal/{trade_id}", headers=headers).status_code == 404
    archived = client.get(f"{BASE}/journal?paper_run_id={old_id}", headers=headers).json()
    assert [row["id"] for row in archived["trades"]] == [trade_id]
    assert (
        client.get(
            f"{BASE}/journal/{trade_id}?paper_run_id={old_id}",
            headers=headers,
        ).status_code
        == 200
    )
    assert client.get(BASE + "/positions", headers=headers).json()["positions"] == []
    assert (
        client.get(
            BASE + "/journal?start=2025-01-01&end=2024-01-01",
            headers=headers,
        ).status_code
        == 422
    )


def test_operator_paths_authenticate_and_live_mode_reads_do_not_publish(dashboard):
    client, c, clock, _ = dashboard
    assert client.get(BASE + "/journal").status_code == 401
    headers = token(client, "viewer")
    c.settings = c.settings.model_copy(update={"trading_mode": TradingMode.LIVE})
    for endpoint, key in (("journal", "trades"), ("positions", "positions")):
        response = client.get(f"{BASE}/{endpoint}", headers=headers)
        assert response.status_code == 200 and response.json()[key] == []
    with pytest.raises(ValueError, match="refuses live"):
        publish_worker_progress(
            c.cache,
            mode="live",
            broker="alpaca",
            now=clock.now(),
            lock_key="lock:test",
            lock_token="test-lease",
            progress={"max_stall_seconds": 60},
            circuit=None,
        )


def test_worker_health_requires_recent_progress_and_the_exact_current_lease(dashboard):
    client, c, clock, _ = dashboard
    headers = token(client, "viewer")
    key, lease = "lock:operator-test", "ephemeral-test-lease"
    assert c.cache._acquire(key, lease, 120)
    publish_worker_progress(
        c.cache,
        mode="paper",
        broker="simulated",
        now=clock.now(),
        lock_key=key,
        lock_token=lease,
        progress={"max_stall_seconds": 60},
        circuit="open",
        providers=[{"name": "fake", "circuit": "open", "consecutive_failures": 3}],
    )
    response = client.get(BASE + "/health", headers=headers)
    assert response.status_code == 200
    assert response.json()["worker"]["status"] == "ok"
    assert response.json()["worker"]["broker_circuit"] == "open"
    assert response.json()["worker"]["providers"][0]["consecutive_failures"] == 3
    assert lease not in response.text and "lease_fingerprint" not in response.text
    clock.advance(timedelta(seconds=61))
    assert client.get(BASE + "/health", headers=headers).json()["worker"]["status"] == "stale"
    publish_worker_progress(
        c.cache,
        mode="paper",
        broker="simulated",
        now=clock.now(),
        lock_key=key,
        lock_token=lease,
        progress={"max_stall_seconds": 60},
        circuit="closed",
    )
    c.cache._release(key, lease)
    assert c.cache._acquire(key, "different-worker-lease", 120)
    body = client.get(BASE + "/health", headers=headers).json()
    assert body["worker"]["status"] == "stale"
    assert body["worker"]["leader_lock"] == "not held by this report"
