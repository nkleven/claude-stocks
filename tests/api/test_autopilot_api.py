"""Paper autopilot API: real cycles through a simulated broker; no live mutations."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from backend.api.app import create_app
from backend.core.credentials import PlatformCredentials
from backend.core.errors import RiskControlStateError
from backend.core.vault import Vault
from backend.database.models import (
    AutopilotState,
    PaperStrategyControl,
    RiskState,
    SessionWatchlist,
    SetupState,
)
from backend.database.repositories.system import AuditRepository
from backend.execution.autopilot import AutopilotService
from backend.execution.runtime import PaperRuntime
from tests.api.conftest import token
from tests.api.test_trading_api import build
from tests.fixtures.trading import rows

PATH = "/api/v1/autopilot"
REASON = {"reason": "Review new entries before tomorrow"}


@pytest.fixture
def sim(db, calendar, cache):
    c, clock, prices, closes = build(db, calendar, cache)
    with TestClient(create_app(c)) as client:
        yield client, c, clock, prices, closes


def test_status_requires_login_and_is_read_only(sim, db):
    client, c, *_ = sim
    assert client.get(PATH).status_code == 401
    out = client.get(PATH, headers=token(client, "viewer"))
    assert out.status_code == 200, out.text
    body = out.json()
    assert body["state"] == "stopped" and "not started" in body["reason"]
    assert body["market_clock"]["is_open"]
    assert body["next_job"]["kind"] == "news"
    assert set(body["last_runs"]) == {
        "trading_cycle",
        "reconciliation",
        "ingestion",
        "market_analysis",
        "daily_report",
        "news",
        "earnings",
        "instruments",
        "model_maintenance",
    }
    assert rows(db, AutopilotState) == []
    c.trader.run_cycle()
    body = client.get(PATH, headers=token(client, "viewer")).json()
    assert body["state"] == "running"
    assert body["last_runs"]["trading_cycle"]["status"] == "succeeded"
    assert body["next_job"]["scheduled_at"] >= body["market_clock"]["timestamp"]


def test_watchlist_reads_do_not_create_snapshots_and_orders_link_to_the_frozen_selection(sim, db):
    client, c, *_ = sim
    path = f"{PATH}/watchlist"
    assert client.get(path).status_code == 401
    viewer = token(client, "viewer")
    assert client.get(path, headers=viewer).json()["watchlist"] is None
    assert rows(db, SessionWatchlist) == []
    assert c.trader.run_cycle().count("submitted") == 1
    snapshot = client.get(path, headers=viewer).json()["watchlist"]
    assert snapshot["id"] and snapshot["entries"]
    orders = client.get("/api/v1/trading/orders", headers=viewer).json()
    assert all(order["watchlist_id"] == snapshot["id"] for order in orders)
    assert all(order["scanner_candidate_id"] is None for order in orders)
    assert client.get(path, params={"session_date": "bad"}, headers=viewer).status_code == 422


def test_paper_strategy_evidence_is_read_only_and_resume_requires_a_trader(sim, db):
    client, c, clock, *_ = sim
    path = f"{PATH}/strategies"
    assert client.get(path).status_code == 401
    viewer, trader = token(client, "viewer"), token(client, "trader")
    response = client.get(path, headers=viewer)
    assert response.status_code == 200
    assert response.json()["results_mode"] == "paper"
    assert all(not s["performance"] for s in response.json()["strategies"])
    with db.session() as s:
        assert s.get(PaperStrategyControl, "trend_following") is None
        s.add(
            PaperStrategyControl(
                strategy="trend_following",
                disabled=True,
                reason="Synthetic negative expectancy",
                updated_by="system",
                updated_at=clock.now(),
                metrics={"trade_count": 20},
            )
        )
    action = f"{path}/trend_following/resume"
    assert client.post(action, headers=viewer, json=REASON).status_code == 403
    assert client.post(action, headers=trader, json={"reason": "  "}).status_code == 422
    response = client.post(action, headers=trader, json=REASON)
    assert response.status_code == 200, response.text
    with db.session() as s:
        row = s.get(PaperStrategyControl, "trend_following")
        assert not row.disabled and row.updated_by == "trader"
        assert row.review_since == clock.now()
    c.strategy_performance.mode = "live"
    response = client.post(action, headers=trader, json=REASON)
    assert response.status_code == 409 and "paper-only" in response.json()["detail"]


def test_traders_pause_and_resume_with_audit_and_no_risk_mutations(sim, db):
    client, c, *_ = sim
    viewer, trader = token(client, "viewer"), token(client, "trader")
    for action in ("pause", "resume"):
        assert client.post(f"{PATH}/{action}", json=REASON).status_code == 401
        assert client.post(f"{PATH}/{action}", json=REASON, headers=viewer).status_code == 403
    paused = client.post(f"{PATH}/pause", json=REASON, headers=trader)
    assert paused.status_code == 200, paused.text
    assert paused.json()["state"] == "paused"
    assert paused.json()["exits_allowed"] and not paused.json()["entries_allowed"]
    cycle = c.trader.run_cycle()
    assert cycle.count("submitted") == 0 and cycle.count("skipped") == 1
    assert rows(db, RiskState)[0].halted is False
    resumed = client.post(f"{PATH}/resume", json={"reason": "Review complete"}, headers=trader)
    assert resumed.status_code == 200 and resumed.json()["state"] == "running"
    with db.session() as s:
        events = AuditRepository(s).list(actor="trader")
        assert {e.action for e in events} >= {"autopilot.paused", "autopilot.resumed"}
        assert all(e.details["reason"] for e in events if e.action.startswith("autopilot."))


@pytest.mark.parametrize("missing", [False, True])
def test_setup_gate_blocks_entries_and_resume_but_preserves_existing_broker_stops(sim, db, missing):
    client, c, _, prices, *_ = sim
    assert c.trader.run_cycle().count("submitted") == 1
    assert c.broker.get_positions()
    with db.session() as s:
        row = s.get(SetupState, 1)
        if missing:
            s.delete(row)
        else:
            row.completed_at = None
    trader = token(client, "trader")
    status = client.get(PATH, headers=trader).json()
    assert status["state"] == "paused" and "setup checklist" in status["reason"]
    assert not status["entries_allowed"] and status["exits_allowed"]
    response = client.post(f"{PATH}/resume", headers=trader, json=REASON)
    assert response.status_code == 409 and "setup checklist" in response.json()["detail"]
    assert c.trader.run_cycle().count("submitted") == 0
    prices["AAA"] = 1.0
    c.trader.reconcile()
    assert c.broker.get_positions() == []


def test_disconnecting_hot_reloads_without_restart_and_fences_old_services_before_broker_reads(
    sim,
    db,
    monkeypatch,
):
    _, c, *_ = sim
    c.vault = Vault([Fernet.generate_key().decode()])
    store = PlatformCredentials(db, c.vault, c.clock, "paper")
    previous = c.trader
    store.save(
        "paper-broker",
        None,
        expected_version=0,
        actor="admin",
        reason="Disconnect before connecting a different paper account.",
    )

    def forbidden_read():
        raise AssertionError("A stale service must never reach the old account.")

    monkeypatch.setattr(c.broker, "get_account", forbidden_read)
    for action in (previous.run_cycle, previous.reconcile, previous.reconciler.run):
        with pytest.raises(RiskControlStateError, match="connection changed"):
            action()
    runtime = PaperRuntime(c)
    refreshed = runtime.refresh()
    assert refreshed.trader is None and refreshed.broker is None
    assert refreshed.credential_versions == (("paper-broker", 1),)
    assert previous.broker is c.broker
    with db.session() as s:
        assert len(AuditRepository(s).list(action="credentials.stale_operation_blocked")) == 3
        assert len(AuditRepository(s).list(action="credentials.applied")) == 1


@pytest.mark.parametrize("failure", ["connection", "lease"])
def test_connection_or_lease_changed_after_approval_blocks_submission(
    sim, db, monkeypatch, failure
):
    _, c, *_ = sim
    c.vault = Vault([Fernet.generate_key().decode()])
    store = PlatformCredentials(db, c.vault, c.clock, "paper")
    decide = c.trader._decide

    def change_after_approval(*args, **kwargs):
        decision = decide(*args, **kwargs)
        if failure == "connection":
            store.save(
                "paper-broker",
                None,
                expected_version=0,
                actor="admin",
                reason="Disconnect while an old service still holds an approval.",
            )
        else:
            c.cache.delete("lock:trading:cycle")
        return decision

    monkeypatch.setattr(c.trader, "_decide", change_after_approval)
    result = c.trader.run_cycle()
    assert result.status.value == "failed" and result.count("submitted") == 0
    assert not c.broker.get_positions()
    if failure == "connection":
        with db.session() as s:
            assert AuditRepository(s).list(action="credentials.stale_operation_blocked")


def test_overlapping_operations_cannot_borrow_each_others_lease(sim, monkeypatch):
    from contextvars import Context

    from backend.core.errors import LockNotAcquiredError
    from backend.core.leader import LeaderLock

    _, c, *_ = sim
    monkeypatch.setattr(LeaderLock, "start_heartbeat", lambda _: None)
    first_context, second_context = Context(), Context()
    first, second = c.trader._operation(), c.trader._operation()
    first_context.run(first.__enter__)
    second_entered, first_exited = False, False
    try:
        c.cache.delete("lock:trading:cycle")
        second_context.run(second.__enter__)
        second_entered = True
        with pytest.raises(LockNotAcquiredError, match="lost its lock"):
            first_context.run(c.trader._guard_connection)
        first_context.run(first.__exit__, None, None, None)
        first_exited = True
        second_context.run(c.trader._guard_connection)
        c.cache.delete("lock:trading:cycle")
        with pytest.raises(LockNotAcquiredError, match="lost its lock"):
            second_context.run(c.trader._guard_connection)
    finally:
        if second_entered:
            second_context.run(second.__exit__, None, None, None)
        if not first_exited:
            first_context.run(first.__exit__, None, None, None)


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"reason": "   "},
        {"reason": "ok"},
        {"reason": "x" * 501},
        {"reason": "Review entries", "risk": 1},
    ],
)
def test_reason_validation(sim, body):
    client, *_ = sim
    response = client.post(f"{PATH}/pause", json=body, headers=token(client, "trader"))
    assert response.status_code == 422


def test_resume_cannot_clear_halts_or_kill_switch(sim, db):
    client, c, *_ = sim
    c.risk.activate_kill_switch("trader", "Investigate unexpected orders")
    c.autopilot.sync()
    trader = token(client, "trader")
    response = client.post(f"{PATH}/resume", json=REASON, headers=trader)
    assert response.status_code == 409 and "cannot clear" in response.json()["detail"]
    body = client.get(PATH, headers=trader).json()
    assert body["state"] == "halted" and not body["exits_allowed"]
    assert rows(db, RiskState)[0].kill_switch
    c.risk.deactivate_kill_switch("admin", "Reviewed broker state")
    with db.session() as s:
        risk = s.get(RiskState, 1)
        risk.halted, risk.halt_reason, risk.halted_at = True, "drawdown", c.clock.now()
    assert client.post(f"{PATH}/resume", json=REASON, headers=trader).status_code == 409
    assert client.get(PATH, headers=trader).json()["exits_allowed"]


def test_without_a_broker_actions_refuse_and_reads_work(client, db):
    viewer, trader = token(client, "viewer"), token(client, "trader")
    body = client.get(PATH, headers=viewer).json()
    assert body["state"] == "stopped" and body["next_job"] is None
    for action in ("pause", "resume"):
        response = client.post(f"{PATH}/{action}", json=REASON, headers=trader)
        assert response.status_code == 409 and "paper broker" in response.json()["detail"]
    assert rows(db, AutopilotState) == []


def test_live_controls_refuse_before_writing_and_status_is_read_only(sim, db):
    _, c, *_ = sim
    service = AutopilotService(c.db, c.trading, c.clock, c.calendar, "live")
    for action in (
        service.sync,
        service.stopped,
        lambda: service.change("paused", "trader", "Review entries"),
        lambda: service.change("running", "trader", "Review complete"),
        service.entry_block_reason,
    ):
        with pytest.raises(RiskControlStateError, match="only in paper"):
            action()
    assert service.status()["state"] == "stopped"
    assert service.status()["next_job"] is None
    assert rows(db, AutopilotState) == []
    with db.session() as s:
        assert not AuditRepository(s).list(action="autopilot.started")


@pytest.mark.parametrize(
    "now,next_open",
    [
        (datetime(2024, 3, 8, 23, tzinfo=UTC), datetime(2024, 3, 11, 13, 30, tzinfo=UTC)),
        (datetime(2024, 7, 4, 15, tzinfo=UTC), datetime(2024, 7, 5, 13, 30, tzinfo=UTC)),
    ],
)
def test_market_clock_and_schedule_cross_dst_and_holidays(sim, now, next_open):
    client, _, clock, *_ = sim
    clock.set(now)
    body = client.get(PATH, headers=token(client, "viewer")).json()
    assert not body["market_clock"]["is_open"]
    assert datetime.fromisoformat(body["market_clock"]["next_open"]) == next_open


def test_failed_job_preview_reports_retry_time(sim):
    _, c, clock, *_ = sim
    c.trader.run_cycle()
    clock.advance(timedelta(minutes=15))
    slot = c.trader.slot()
    from backend.database.repositories.trading import WorkerRunRepository

    with c.db.session() as s:
        run = WorkerRunRepository(s).start(
            mode="paper",
            kind="trading_cycle",
            slot=slot,
            triggered_by="worker",
            started_at=clock.now(),
        )
        run.status, run.finished_at = "failed", clock.now()
    ready = c.autopilot.schedule.ready_at("trading_cycle", slot)
    assert ready == clock.now() + timedelta(minutes=5)
    assert not c.autopilot.schedule.due("trading_cycle", slot, clock.now())
