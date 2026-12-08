"""Metrics endpoint, login throttle counters, and Sentry event scrubbing."""

from __future__ import annotations

from copy import copy
from datetime import timedelta

import fakeredis
from prometheus_client.parser import text_string_to_metric_families
from pydantic import SecretStr
from sqlalchemy import func, select

from backend.core.cache import MemoryCache, RedisCache
from backend.core.enums import TradingMode
from backend.core.logging import register_secrets
from backend.database.models import AuditEvent, PaperRun, WorkerRun
from backend.database.repositories.paper_runs import rollover
from backend.execution.operator_health import publish_worker_progress
from backend.monitoring import Metrics, before_send
from tests.api.conftest import token
from tests.api.test_operator_overview import dashboard as dashboard


def test_metrics_are_off_without_a_token(client):
    assert client.get("/metrics").status_code == 404


def test_metrics_need_the_token_and_report_state(client, container):
    container.settings = container.settings.model_copy(
        update={"metrics_token": SecretStr("metrics-token-123456")}
    )
    assert client.get("/metrics").status_code == 401
    bad = client.get("/metrics", headers={"Authorization": "Bearer wrong"})
    assert bad.status_code == 401
    headers = token(client, "admin")
    client.post(
        "/api/v1/risk/kill-switch/activate", headers=headers, json={"reason": "metrics test"}
    )
    r = client.get("/metrics", headers={"Authorization": "Bearer metrics-token-123456"})
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/plain")
    text = r.text
    assert "ats_kill_switch_active 1.0" in text
    assert "ats_entries_allowed 0.0" in text
    assert "ats_database_up 1.0" in text
    assert 'ats_notifications_last_hour{status="skipped"}' in text
    assert 'route="/api/v1/risk/kill-switch/activate"' in text  # templates, not raw paths
    assert "ats_scrape_errors_total 0.0" in text
    assert "metrics-token-123456" not in text


def test_a_failing_probe_does_not_break_the_scrape(client, container, monkeypatch):
    container.settings = container.settings.model_copy(
        update={"metrics_token": SecretStr("t" * 16)}
    )

    def boom():
        raise RuntimeError("db gone")

    monkeypatch.setattr(container.risk, "status", boom)
    r = client.get("/metrics", headers={"Authorization": "Bearer " + "t" * 16})
    assert r.status_code == 200
    assert "ats_scrape_errors_total 1.0" in r.text and "ats_open_trades" in r.text
    again = client.get("/metrics", headers={"Authorization": "Bearer " + "t" * 16})
    assert "ats_scrape_errors_total 2.0" in again.text


def sample(body, name, **labels):
    return next(
        row.value
        for family in text_string_to_metric_families(body)
        for row in family.samples
        if row.name == name and all(row.labels.get(key) == value for key, value in labels.items())
    )


def test_paper_metrics_read_current_run_without_broker_calls_or_mutations(dashboard, monkeypatch):
    _, c, clock, _ = dashboard
    c.trader.run_cycle(triggered_by="system")
    c.trader.reconcile(triggered_by="system")
    clock.advance(timedelta(minutes=1))
    with c.db.session() as s:
        run = s.scalar(select(PaperRun).where(PaperRun.ended_at.is_(None)))
        for offset, broker, run_id, status in (
            (30, "simulated", run.id, "failed"),
            (20, "simulated", run.id, "partial"),
            (0.5, "simulated", run.id, "failed"),
            (5, "alpaca", None, "failed"),
            (5, "simulated", None, "failed"),
            (90, "simulated", run.id, "failed"),
        ):
            at = clock.now() - timedelta(minutes=offset)
            s.add(
                WorkerRun(
                    mode="paper",
                    broker=broker,
                    paper_run_id=run_id,
                    kind="trading_cycle",
                    slot=at,
                    status=status,
                    triggered_by="system",
                    started_at=at,
                    finished_at=at + timedelta(seconds=12),
                )
            )
        before = s.scalar(select(func.count()).select_from(AuditEvent))

    def forbidden(*args, **kwargs):
        raise AssertionError("A metrics scrape must not contact the broker.")

    for method in ("get_account", "get_positions", "list_orders", "submit_order", "cancel_order"):
        monkeypatch.setattr(c.broker, method, forbidden)
    metrics = Metrics()
    body = metrics.render(c).decode()
    assert sample(body, "ats_worker_job_failures_last_hour", kind="trading_cycle") == 3
    assert sample(body, "ats_cycle_last_duration_seconds") == 12
    assert sample(body, "ats_order_outcomes", status="filled") >= 1
    assert sample(body, "ats_reconciliation_clean_ratio") == 1
    assert sample(body, "ats_worker_heartbeat_healthy") == 0
    assert sample(body, "ats_data_freshness", symbol="AAA", status="fresh") == 1
    assert sample(body, "ats_scrape_errors_total") == 0
    with c.db.session() as s:
        assert s.scalar(select(func.count()).select_from(AuditEvent)) == before
        rollover(
            s,
            broker="simulated",
            expected_run_id=run.id,
            label="New metrics-only episode",
            actor="admin",
            reason="Prove archived results are not mixed.",
            now=clock.now(),
        )
    current = metrics.render(c).decode()
    assert sample(current, "ats_worker_job_failures_last_hour", kind="trading_cycle") == 0
    assert sample(current, "ats_order_outcomes", status="filled") == 0
    assert "ats_cycle_last_duration_seconds" not in current
    with c.db.session() as s:
        s.scalar(select(PaperRun).where(PaperRun.ended_at.is_(None))).ended_at = clock.now()
    unassigned = metrics.render(c).decode()
    assert sample(unassigned, "ats_worker_job_failures_last_hour", kind="trading_cycle") == 0
    assert "ats_cycle_last_duration_seconds" not in unassigned


def test_paper_metrics_require_exact_fresh_leader_and_follow_hot_container(dashboard):
    _, c, clock, _ = dashboard
    metrics = Metrics()
    key, lease = "lock:metrics-test", "ephemeral-metrics-lease"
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
    )
    body = metrics.render(c).decode()
    assert sample(body, "ats_worker_heartbeat_healthy") == 1
    assert sample(body, "ats_worker_leader_held") == 1
    assert sample(body, "ats_broker_circuit_open") == 1
    assert lease not in body
    clock.advance(timedelta(seconds=61))
    stale = metrics.render(c).decode()
    assert sample(stale, "ats_worker_heartbeat_healthy") == 0
    assert "ats_broker_circuit_open" not in stale
    c.cache._release(key, lease)
    assert c.cache._acquire(key, "different-metrics-lease", 120)
    assert sample(metrics.render(c).decode(), "ats_worker_leader_held") == 0
    readonly = copy(c)
    readonly.settings = c.settings.model_copy(update={"trading_mode": TradingMode.LIVE})
    current = metrics.render(readonly).decode()
    assert 'mode="live"' in current and "ats_autopilot_state" not in current
    assert "ats_autopilot_state" in metrics.render(c).decode()


def test_counters_expire_per_window():
    now = [0.0]
    mem = MemoryCache(monotonic=lambda: now[0])
    assert [mem.incr("k", 10) for _ in range(3)] == [1, 2, 3]
    assert 9 < mem.ttl("k") <= 10
    now[0] = 10.5
    assert mem.incr("k", 10) == 1
    redis = RedisCache(client=fakeredis.FakeRedis(decode_responses=True))
    assert [redis.incr("k", 10) for _ in range(2)] == [1, 2]
    assert 9 < redis.ttl("k") <= 10 and redis.ttl("missing") is None


def test_sentry_events_are_scrubbed():
    register_secrets(["SENTRYSECRET-98765"])
    event = {
        "message": "auth failed with SENTRYSECRET-98765",
        "exception": {"values": [{"value": "token SENTRYSECRET-98765"}]},
        "request": {"url": "/x", "data": {"password": "p"}, "headers": {"Authorization": "x"}},
        "user": {"username": "someone"},
    }
    out = before_send(event, {})
    assert "SENTRYSECRET" not in str(out)
    assert out["request"] == {"url": "/x"} and "user" not in out
