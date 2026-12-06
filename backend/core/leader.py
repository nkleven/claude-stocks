"""Leader election for the worker: at most one process runs the schedule.

A lock with a time-to-live in the cache (Redis in deployment), renewed by a
heartbeat thread. The holder checks ``held`` before anything with side effects;
if a renewal fails (Redis unreachable, or the lock expired and another worker
took it) ``held`` turns false at once and stays false until re-acquired.
Redis failures fail closed: no lock, no leadership.
"""

from __future__ import annotations

import threading
import uuid

from backend.core.cache import Cache
from backend.core.logging import get_logger

log = get_logger(__name__)


class LeaderLock:
    def __init__(self, cache: Cache, name: str = "worker:leader", ttl_seconds: float = 60.0):
        if ttl_seconds < 3:
            raise ValueError("leader lock TTL must be at least 3 seconds")
        self.cache = cache
        self.key = f"lock:{name}"
        self.ttl = ttl_seconds
        self.token = uuid.uuid4().hex
        self._held = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def held(self) -> bool:
        return self._held.is_set()

    def acquire(self) -> bool:
        """Become (or stay) the leader. A holder renews; a holder whose lock
        expired unnoticed competes for it again like anyone else."""
        if self.held and self.renew():
            return True
        if self.cache._acquire(self.key, self.token, self.ttl):
            self._held.set()
            log.info("worker leadership acquired")
            return True
        return False

    def renew(self) -> bool:
        if self.cache._extend(self.key, self.token, self.ttl):
            return True
        if self.held:
            log.error("worker leadership lost: stopping all scheduled work")
        self._held.clear()
        return False

    def release(self) -> None:
        self.stop_heartbeat()
        if self.held:
            self.cache._release(self.key, self.token)
            self._held.clear()

    # -- heartbeat ------------------------------------------------------------------

    def start_heartbeat(self) -> None:
        if self._thread is not None:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._beat, name="leader-heartbeat", daemon=True)
        self._thread.start()

    def _beat(self) -> None:
        while not self._stop.wait(self.ttl / 3):
            if self.held:
                self.renew()

    def stop_heartbeat(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None
