"""Health, readiness, system status, configuration, market clock/calendar and audit."""

from __future__ import annotations

import hmac
from datetime import date, timedelta
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from backend import __version__
from backend.api.deps import CurrentUser, get_container, require_admin, require_viewer
from backend.api.schemas import AuditEventOut, CalendarOut, JobOut, MarketClockOut, SessionOut
from backend.container import AppContainer
from backend.database.repositories.system import AuditRepository

router = APIRouter(tags=["system"])


@router.get("/health")
def health() -> dict[str, str]:
    """Liveness: the process is up. No dependencies checked, no auth."""
    return {"status": "ok"}


@router.get("/ready")
def ready(response: Response, container: AppContainer = Depends(get_container)) -> dict[str, Any]:
    """Readiness: the database is reachable. Redis loss degrades but does not fail readiness."""
    db_ok = container.db.ping()
    cache_ok = container.cache.ping()
    if not db_ok:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    return {
        "status": "ready" if db_ok else "not_ready",
        "database": "ok" if db_ok else "unavailable",
        "cache": {"backend": container.cache.backend, "ok": cache_ok},
    }


@router.get("/metrics", include_in_schema=False)
def metrics(request: Request, container: AppContainer = Depends(get_container)) -> Response:
    """Prometheus metrics. Off (404) unless METRICS_TOKEN is set; then the token
    must be sent as ``Authorization: Bearer <token>``."""
    expected = container.settings.metrics_token
    if expected is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Not Found")
    sent = request.headers.get("authorization", "")
    scheme, _, value = sent.partition(" ")
    if scheme.lower() != "bearer" or not hmac.compare_digest(
        value.encode(), expected.get_secret_value().encode()
    ):
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            "invalid metrics token",
            headers={"WWW-Authenticate": "Bearer"},
        )
    body = generate_latest(request.app.state.metrics.registry)
    return Response(body, media_type=CONTENT_TYPE_LATEST)


@router.get("/api/v1/system/status")
def system_status(
    _: CurrentUser = Depends(require_viewer), container: AppContainer = Depends(get_container)
) -> dict[str, Any]:
    now = container.clock.now()
    clock = container.calendar.clock(now)
    return {
        "app": container.settings.app_name,
        "version": __version__,
        "environment": container.settings.environment.value,
        "server_time": now,
        "trading_mode": container.settings.trading_mode.value,
        "live_trading_enabled": container.settings.live_trading_enabled,
        "trading_config": {"path": container.trading.path, "sha256": container.trading.sha256},
        "market": MarketClockOut.model_validate(clock, from_attributes=True),
        "database": "ok" if container.db.ping() else "unavailable",
        "cache": {"backend": container.cache.backend, "ok": container.cache.ping()},
        "providers": container.registry.status(),
        "routing": container.registry.routing_table(),
    }


@router.get("/api/v1/system/config")
def trading_config(
    _: CurrentUser = Depends(require_viewer), container: AppContainer = Depends(get_container)
) -> dict[str, Any]:
    """The active trading rules (contains no secrets)."""
    return {
        "sha256": container.trading.sha256,
        "config": container.trading.config.model_dump(mode="json"),
    }


@router.get("/api/v1/market/clock", response_model=MarketClockOut)
def market_clock(
    _: CurrentUser = Depends(require_viewer), container: AppContainer = Depends(get_container)
):
    return MarketClockOut.model_validate(
        container.calendar.clock(container.clock.now()), from_attributes=True
    )


@router.get("/api/v1/market/calendar", response_model=CalendarOut)
def market_calendar(
    start: date,
    end: date,
    _: CurrentUser = Depends(require_viewer),
    container: AppContainer = Depends(get_container),
):
    if end < start or (end - start) > timedelta(days=3660):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "range must be 0-10 years")
    cal = container.calendar
    sessions = [
        SessionOut(date=d, open=s.open, close=s.close, early_close=s.early_close)
        for d in cal.sessions(start, end)
        for s in [cal.session(d)]
    ]
    holidays: dict[date, str] = {}
    d = start
    while d <= end:
        name = cal.holiday_name(d)
        if name:
            holidays[d] = name
        d += timedelta(days=1)
    return CalendarOut(sessions=sessions, holidays=holidays)


@router.get("/api/v1/jobs/{job_id}", response_model=JobOut)
def get_job(
    job_id: str,
    _: CurrentUser = Depends(require_viewer),
    container: AppContainer = Depends(get_container),
) -> JobOut:
    """Status and result of any background job (ingestion, signal generation)."""
    record = container.jobs.get(job_id)
    if record is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "unknown or expired job")
    return JobOut.model_validate(record)


@router.get("/api/v1/audit", response_model=list[AuditEventOut])
def audit_log(
    action: str | None = None,
    actor: str | None = None,
    limit: int = Query(100, ge=1, le=1000),
    _: CurrentUser = Depends(require_admin),
    container: AppContainer = Depends(get_container),
):
    with container.db.session() as s:
        return [
            AuditEventOut.model_validate(e) for e in AuditRepository(s).list(action, actor, limit)
        ]
