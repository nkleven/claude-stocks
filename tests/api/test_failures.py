"""Failure modes with the real clients pointed at dead endpoints: what keeps
working, what stops, and that nothing fails open where it must fail closed."""

from __future__ import annotations

import pytest
from pydantic import SecretStr

from backend.core.cache import RedisCache
from backend.core.errors import LockNotAcquiredError
from backend.core.leader import LeaderLock
from backend.database.session import Database
from tests.api.conftest import token

DEAD_REDIS = "redis://127.0.0.1:1/0"  # nothing listens on port 1
DEAD_DB = "postgresql+psycopg://nobody:nothing@127.0.0.1:1/none"


def test_redis_down_cache_degrades_and_locks_fail_closed():
    cache = RedisCache(DEAD_REDIS)
    assert cache.ping() is False
    assert cache.get("k") is None and cache.incr("k", 10) is None and cache.ttl("k") is None
    cache.set("k", "v")  # no exception: the value just is not cached
    with pytest.raises(LockNotAcquiredError), cache.lock("job"):
        pass
    assert LeaderLock(cache).acquire() is False  # no worker runs trading jobs


def test_database_down_is_reported_not_hidden(client, container, monkeypatch):
    dead = Database(DEAD_DB)
    assert dead.ping() is False
    dead.dispose()
    monkeypatch.setattr(container.db, "ping", lambda: False)
    r = client.get("/ready")
    assert r.status_code == 503 and r.json()["database"] == "unavailable"
    assert client.get("/health").status_code == 200  # liveness: the process is up


def test_metrics_report_outages(client, container, monkeypatch):
    container.settings = container.settings.model_copy(
        update={"metrics_token": SecretStr("m" * 20)}
    )
    monkeypatch.setattr(container.db, "ping", lambda: False)
    monkeypatch.setattr(container.cache, "ping", lambda: False)
    r = client.get("/metrics", headers={"Authorization": "Bearer " + "m" * 20})
    assert "ats_database_up 0.0" in r.text and "ats_cache_up 0.0" in r.text


def test_kill_switch_works_while_notifications_and_cache_are_down(client, container, monkeypatch):
    headers = token(client, "trader")

    def smtp_down(*a, **k):
        raise RuntimeError("smtp unreachable")

    monkeypatch.setattr(container.notifications, "_route", smtp_down)
    monkeypatch.setattr(container.cache, "incr", lambda key, ttl: None)
    r = client.post(
        "/api/v1/risk/kill-switch/activate", headers=headers, json={"reason": "outage drill"}
    )
    assert r.status_code == 200 and r.json()["kill_switch"] is True
    assert r.json()["trading_allowed"] is False
