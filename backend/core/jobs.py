"""Background job execution for long-running operator requests (e.g. ingestion).

Jobs run in a small thread pool in the process that accepted them; their status is
kept in the cache (Redis in deployment) so any API replica can report it. Durable
scheduling arrives with the worker in Phase 6.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from backend.core.cache import Cache
from backend.core.clock import Clock
from backend.core.errors import LockNotAcquiredError
from backend.core.logging import get_logger, redact

log = get_logger(__name__)
JOB_TTL_SECONDS = 7 * 24 * 3600


class JobManager:
    def __init__(self, cache: Cache, clock: Clock, max_workers: int = 2, inline: bool = False):
        self.cache = cache
        self.clock = clock
        self.inline = inline
        self._executor = (
            None if inline else ThreadPoolExecutor(max_workers, thread_name_prefix="job")
        )

    def _key(self, job_id: str) -> str:
        return f"job:{job_id}"

    def _update(self, job_id: str, **fields: Any) -> dict[str, Any]:
        record = self.cache.get_json(self._key(job_id)) or {"job_id": job_id}
        record.update(fields)
        self.cache.set_json(self._key(job_id), record, ttl_seconds=JOB_TTL_SECONDS)
        return record

    def submit(
        self,
        kind: str,
        params: dict[str, Any],
        fn: Callable[[], Any],
        submitted_by: str,
    ) -> dict[str, Any]:
        job_id = uuid.uuid4().hex
        record = self._update(
            job_id,
            kind=kind,
            params=params,
            status="queued",
            submitted_by=submitted_by,
            submitted_at=self.clock.now().isoformat(),
        )
        if self._executor is None:
            self._execute(job_id, fn)
            return self.get(job_id) or record
        self._executor.submit(self._execute, job_id, fn)
        return record

    def _execute(self, job_id: str, fn: Callable[[], Any]) -> None:
        self._update(job_id, status="running", started_at=self.clock.now().isoformat())
        try:
            result = fn()
        except LockNotAcquiredError as exc:
            self._update(
                job_id, status="rejected", error=str(exc), finished_at=self.clock.now().isoformat()
            )
            return
        except Exception as exc:
            log.exception("job failed", extra={"job_id": job_id})
            self._update(
                job_id,
                status="failed",
                error=f"{type(exc).__name__}: {redact(str(exc))}",
                finished_at=self.clock.now().isoformat(),
            )
            return
        summary = result.summary() if hasattr(result, "summary") else {}
        self._update(
            job_id,
            status="finished",
            run_id=getattr(result, "run_id", None),
            result=summary,
            finished_at=self.clock.now().isoformat(),
        )

    def get(self, job_id: str) -> dict[str, Any] | None:
        return self.cache.get_json(self._key(job_id))

    def shutdown(self) -> None:
        if self._executor is not None:
            self._executor.shutdown(wait=False, cancel_futures=True)
