"""Notifications: the stored record of every operational event (viewer) and a
test message (admin). Where messages go is a deployment setting (SMTP_*)."""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, status

from backend.api.deps import CurrentUser, get_container, require_admin, require_viewer
from backend.api.schemas import NotificationOut, NotificationStatusOut
from backend.container import AppContainer
from backend.core.events import EventKind

router = APIRouter(prefix="/api/v1/notifications", tags=["notifications"])

KindName = Literal[tuple(k.value for k in EventKind)]  # type: ignore[valid-type]


@router.get("", response_model=list[NotificationOut])
def list_notifications(
    kind: KindName | None = None,
    notification_status: Literal["sent", "failed", "suppressed", "skipped"] | None = Query(
        default=None, alias="status"
    ),
    severity: Literal["info", "warning", "critical"] | None = None,
    limit: int = Query(default=50, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    _: CurrentUser = Depends(require_viewer),
    container: AppContainer = Depends(get_container),
):
    return container.notifications.list(
        kind=kind, status=notification_status, severity=severity, limit=limit, offset=offset
    )


@router.get("/status", response_model=NotificationStatusOut)
def notification_status(
    _: CurrentUser = Depends(require_viewer),
    container: AppContainer = Depends(get_container),
):
    return container.notifications.status()


@router.post("/test", response_model=NotificationOut, status_code=status.HTTP_201_CREATED)
def send_test(
    user: CurrentUser = Depends(require_admin),
    container: AppContainer = Depends(get_container),
):
    """Send a test message through every configured channel."""
    out = container.notifications.emit(
        EventKind.TEST,
        "Test notification",
        f"Test message requested by {user.username}. If you received this, e-mail "
        "notifications work.",
    )
    if out is None:
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, "notification not recorded")
    return out
