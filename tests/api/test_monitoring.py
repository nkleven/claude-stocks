"""Metrics endpoint, login throttle counters, and Sentry event scrubbing."""

from __future__ import annotations

import fakeredis
from pydantic import SecretStr

from backend.core.cache import MemoryCache, RedisCache
from backend.core.logging import register_secrets
from backend.monitoring import before_send
from tests.api.conftest import token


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
