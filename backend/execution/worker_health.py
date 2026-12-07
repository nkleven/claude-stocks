"""A liveness endpoint for the worker, for platforms that probe over HTTP
(Azure Container Apps ignores the image's Docker ``HEALTHCHECK``).

The worker serves no API. With ``WORKER_HEALTH_PORT`` set, ``trading worker run``
starts this small server on a daemon thread. ``GET /health`` answers:

* 200 while the schedule loop is making progress: a pass started or finished
  within ``WORKER_HEALTH_MAX_STALL_SECONDS``. A standby worker (another process
  holds the leader lock) is healthy: it is waiting by design.
* 503 when the loop has stalled (a pass hung, or the loop thread died), so the
  platform restarts the container.

The body is a small JSON document (leadership, seconds since progress). It holds
no secrets, account data or job details.
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from backend.core.logging import get_logger

log = get_logger(__name__)


class WorkerHeartbeat:
    """Progress marks from the worker loop; read by the health endpoint."""

    def __init__(self, max_stall_seconds: float, monotonic: Callable[[], float] = time.monotonic):
        if max_stall_seconds <= 0:
            raise ValueError("max_stall_seconds must be positive")
        self.max_stall = float(max_stall_seconds)
        self._monotonic = monotonic
        self._lock = threading.Lock()
        self._last_progress = monotonic()
        self._passes = 0
        self._failed_streak = 0
        self._stopped = False

    def beat(self, *, finished_pass: bool = False, failed: bool = False) -> None:
        with self._lock:
            self._last_progress = self._monotonic()
            if finished_pass:
                self._passes += 1
                self._failed_streak = self._failed_streak + 1 if failed else 0

    def stopped(self) -> None:
        with self._lock:
            self._stopped = True

    def status(self, leader: bool | None = None) -> tuple[bool, dict[str, Any]]:
        with self._lock:
            since = self._monotonic() - self._last_progress
            healthy = not self._stopped and since <= self.max_stall
            body: dict[str, Any] = {
                "status": "ok" if healthy else "stalled",
                "seconds_since_progress": round(since, 1),
                "max_stall_seconds": self.max_stall,
                "passes": self._passes,
                # Passes that raised (e.g. the database is unreachable). Reported, not
                # judged: restarting the container does not fix a dependency outage.
                "consecutive_failed_passes": self._failed_streak,
            }
        if leader is not None:
            body["leader"] = leader
        return healthy, body


class WorkerHealthServer:
    def __init__(
        self,
        heartbeat: WorkerHeartbeat,
        port: int,
        host: str = "0.0.0.0",  # noqa: S104 - the container's probe reaches the pod IP
        leader: Callable[[], bool] | None = None,
    ):
        self.heartbeat = heartbeat
        self.leader = leader
        hb, lead = heartbeat, leader

        class Handler(BaseHTTPRequestHandler):
            server_version = "worker"
            sys_version = ""

            def do_GET(self) -> None:
                if self.path.split("?", 1)[0] not in ("/health", "/healthz"):
                    self._send(404, {"detail": "not found"})
                    return
                healthy, body = hb.status(lead() if lead is not None else None)
                self._send(200 if healthy else 503, body)

            def _send(self, code: int, body: dict[str, Any]) -> None:
                raw = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *args: Any) -> None:  # probes every few seconds: stay quiet
                return

        self._httpd = ThreadingHTTPServer((host, port), Handler)
        self._httpd.daemon_threads = True
        self._thread: threading.Thread | None = None

    @property
    def port(self) -> int:
        return int(self._httpd.server_address[1])

    def start(self) -> None:
        self._thread = threading.Thread(
            target=self._httpd.serve_forever, name="worker-health", daemon=True
        )
        self._thread.start()
        log.info("worker health endpoint listening", extra={"port": self.port})

    def stop(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None
