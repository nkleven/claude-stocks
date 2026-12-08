"""Bounded authenticated SSE invalidations; no credentials or account values in frames."""

from __future__ import annotations

import asyncio
import json
import threading
import time
import uuid

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from sqlalchemy.exc import SQLAlchemyError
from starlette.background import BackgroundTask

from backend.api.browser_session import credential
from backend.api.deps import (
    CurrentUser,
    _authenticate,
    get_container,
    oauth2_scheme,
    require_viewer,
)
from backend.container import AppContainer
from backend.core.logging import get_logger
from backend.execution.event_cursor import event_revision

router = APIRouter(prefix="/api/v1/events", tags=["events"])
log = get_logger("backend.api.events")
STREAM_SECONDS = 55.0
POLL_SECONDS = 2.0


class StreamSlots:
    def __init__(self):
        self._lock = threading.Lock()
        self._leases: dict[str, tuple[str, float]] = {}

    def acquire(self, username: str) -> str:
        now = time.monotonic()
        with self._lock:
            self._leases = {key: value for key, value in self._leases.items() if value[1] > now}
            if (
                len(self._leases) >= 64
                or sum(user == username for user, _ in self._leases.values()) >= 3
            ):
                raise HTTPException(
                    429,
                    "Too many live-update connections. Close another dashboard tab.",
                    headers={"Retry-After": "15"},
                )
            lease = uuid.uuid4().hex
            self._leases[lease] = username, now + STREAM_SECONDS + 15
            return lease

    def release(self, lease: str) -> None:
        with self._lock:
            self._leases.pop(lease, None)


@router.get("/stream")
async def stream(
    request: Request,
    user: CurrentUser = Depends(require_viewer),
    container: AppContainer = Depends(get_container),
    token: str | None = Depends(oauth2_scheme),
):
    raw_token = credential(request, token, container.settings.effective_jwt_secret())
    slots: StreamSlots = request.app.state.event_slots
    lease = slots.acquire(user.username)

    async def frames():
        deadline = time.monotonic() + STREAM_SECONDS
        previous = None
        try:
            yield "retry: 3000\n\n"
            while time.monotonic() < deadline and not await request.is_disconnected():
                try:
                    await asyncio.to_thread(
                        _authenticate, raw_token, container, allow_pending=False
                    )
                except HTTPException:
                    yield "event: auth_required\ndata: {}\n\n"
                    return
                revision = await asyncio.to_thread(
                    event_revision,
                    container.db,
                    container.settings.trading_mode.value,
                    container.clock.now().replace(second=0, microsecond=0),
                )
                if revision != previous:
                    payload = json.dumps({"revision": revision}, separators=(",", ":"))
                    yield f"id: {revision}\nevent: refresh\ndata: {payload}\n\n"
                    previous = revision
                else:
                    yield ": heartbeat\n\n"
                await asyncio.sleep(POLL_SECONDS)
        except (SQLAlchemyError, OSError) as exc:
            log.error("event_stream_failed", extra={"error_type": type(exc).__name__})
            yield "event: unavailable\ndata: {}\n\n"
        finally:
            slots.release(lease)

    return StreamingResponse(
        frames(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store, no-transform", "X-Accel-Buffering": "no"},
        background=BackgroundTask(slots.release, lease),
    )
