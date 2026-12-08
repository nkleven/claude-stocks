"""Notifications: the stored record of every operational event (viewer) and a
test message (admin). Where messages go is a deployment setting (SMTP_*)."""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from backend.api.deps import CurrentUser, get_container, require_admin, require_viewer
from backend.api.schemas import NotificationOut, NotificationStatusOut
from backend.container import AppContainer
from backend.core.credentials import PlatformCredentials
from backend.core.enums import TradingMode
from backend.core.errors import ConfigurationError
from backend.core.events import EventKind
from backend.notifications.channels import WebhookChannel, WebhookFormat

router = APIRouter(prefix="/api/v1/notifications", tags=["notifications"])

KindName = Literal[tuple(k.value for k in EventKind)]  # type: ignore[valid-type]


class WebhookRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    expected_version: int = Field(ge=0)
    reason: str = Field(min_length=3, max_length=500)
    url: SecretStr = Field(default=SecretStr(""), max_length=2048)
    format: WebhookFormat = "generic"
    authorization: SecretStr = Field(default=SecretStr(""), max_length=4096)
    token: SecretStr = Field(default=SecretStr(""), max_length=4096)
    user: SecretStr = Field(default=SecretStr(""), max_length=4096)
    clear: bool = False


@router.get("/webhook")
def webhook_status(
    _: CurrentUser = Depends(require_viewer),
    c: AppContainer = Depends(get_container),
):
    channel = next(
        (channel for channel in c.notifications.channels if isinstance(channel, WebhookChannel)),
        None,
    )
    return {
        "version": dict(c.credential_versions).get("notifications.webhook", 0),
        "configured": channel is not None,
        "format": channel.format if channel is not None else None,
    }


@router.post("/webhook")
def save_webhook(
    body: WebhookRequest,
    user: CurrentUser = Depends(require_admin),
    c: AppContainer = Depends(get_container),
):
    if c.settings.trading_mode is not TradingMode.PAPER:
        raise HTTPException(403, "Webhook changes are paper-only; live mode is refused.")
    values = {
        "url": body.url.get_secret_value(),
        "format": body.format,
        "authorization": body.authorization.get_secret_value(),
        "token": body.token.get_secret_value(),
        "user": body.user.get_secret_value(),
    }
    try:
        if not body.clear:
            WebhookChannel(
                values["url"],
                format=body.format,
                authorization=values["authorization"],
                token=values["token"],
                user=values["user"],
            )
        version = PlatformCredentials(c.db, c.vault, c.clock, "paper").save(
            "notifications.webhook",
            None if body.clear else {name: value for name, value in values.items() if value},
            expected_version=body.expected_version,
            actor=user.username,
            reason=body.reason,
        )
    except (ValueError, ConfigurationError) as exc:
        raise HTTPException(422, str(exc)) from None
    return {"version": version, "configured": not body.clear, "validated_online": False}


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
        f"Test message requested by {user.username}. The selected channel accepted this test. "
        "Check each intended destination; acceptance is not proof of human receipt.",
        actor=user.username,
    )
    if out is None:
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, "notification not recorded")
    return out
