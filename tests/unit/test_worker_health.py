"""The worker's liveness endpoint (WORKER_HEALTH_PORT)."""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request

import httpx
import pytest

from backend.core.config import Settings
from backend.execution.worker_health import (
    ExternalHeartbeat,
    WorkerHealthServer,
    WorkerHeartbeat,
    WorkerWatchdog,
)


def _get(port: int, path: str = "/health") -> tuple[int, dict]:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=3) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


def test_heartbeat_reports_a_stall_after_the_limit():
    t = [0.0]
    hb = WorkerHeartbeat(max_stall_seconds=100, monotonic=lambda: t[0])
    t[0] = 99
    assert hb.status()[0]
    t[0] = 101
    healthy, body = hb.status(leader=False)
    assert not healthy and body["status"] == "stalled" and body["leader"] is False
    hb.beat(finished_pass=True, failed=True)
    hb.beat(finished_pass=True, failed=True)
    healthy, body = hb.status()
    # A failing dependency is reported but does not fail liveness (no restart loop).
    assert healthy and body["passes"] == 2 and body["consecutive_failed_passes"] == 2
    hb.beat(finished_pass=True)
    assert hb.status()[1]["consecutive_failed_passes"] == 0
    hb.stopped()
    assert not hb.status()[0]
    with pytest.raises(ValueError):
        WorkerHeartbeat(max_stall_seconds=0)


def test_health_server_answers_200_then_503():
    t = [0.0]
    hb = WorkerHeartbeat(max_stall_seconds=60, monotonic=lambda: t[0])
    leader = threading.Event()
    srv = WorkerHealthServer(hb, port=0, host="127.0.0.1", leader=leader.is_set)
    srv.start()
    try:
        code, body = _get(srv.port)
        # A standby worker (no leader lock) is healthy: it waits by design.
        assert code == 200 and body["status"] == "ok" and body["leader"] is False
        leader.set()
        assert _get(srv.port, "/healthz")[1]["leader"] is True
        t[0] = 61
        code, body = _get(srv.port)
        assert code == 503 and body["status"] == "stalled"
        assert _get(srv.port, "/other")[0] == 404
    finally:
        srv.stop()


def test_settings_default_to_no_health_endpoint():
    s = Settings(_env_file=None)
    assert s.worker_health_port is None
    assert s.worker_health_max_stall_seconds == 3600


def test_watchdog_exits_stalled_worker_but_not_clean_shutdown():
    now = [0]
    hb = WorkerHeartbeat(60, monotonic=lambda: now[0])
    exits = []
    watchdog = WorkerWatchdog(hb, fatal=exits.append)
    assert watchdog.check() and exits == []
    now[0] = 61
    assert not watchdog.check() and exits == [1]
    hb.stopped()
    assert watchdog.check() and exits == [1]
    watchdog.start()
    watchdog.stop()


def test_external_heartbeat_is_bounded_no_redirect_and_never_logs_url(caplog):
    now, requests = [0], []

    def handle(request):
        requests.append(request)
        return httpx.Response(503)

    heartbeat = ExternalHeartbeat(
        "https://monitor.example/private-secret-token",
        monotonic=lambda: now[0],
        transport=httpx.MockTransport(handle),
    )
    try:
        heartbeat.ping()
        heartbeat.ping()
        assert len(requests) == 1
        assert requests[0].content == b""
        assert "private-secret-token" not in caplog.text
        now[0] = 61
        heartbeat.ping()
        assert len(requests) == 2
    finally:
        heartbeat.close()


@pytest.mark.parametrize(
    "url", ["http://example.com/ping", "file:///etc/passwd", "https://user:pass@example.com/ping"]
)
def test_heartbeat_refuses_insecure_or_embedded_credentials(url):
    with pytest.raises(ValueError):
        Settings(_env_file=None, heartbeat_url=url)
