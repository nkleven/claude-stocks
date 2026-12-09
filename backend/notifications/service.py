"""Turns operational events into stored notifications and delivers them.

Rules, in order: disabled kinds and events below ``min_severity`` are stored as
``skipped``; with no delivery channel configured, ``skipped``; the same
de-duplication key already sent within ``dedup_minutes`` is ``suppressed``
(or without expiry when ``dedup_forever`` is explicitly set for session events);
non-critical events beyond ``max_per_hour`` are ``suppressed``; otherwise the
message goes to every channel (``sent`` if any accepted it, else ``failed``).
Every event is also written to the log. A broken mail server opens a circuit
breaker so callers are not slowed down by timeouts; ``emit`` never raises.
Text is redacted of known secrets before it is stored or sent.
"""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any

from sqlalchemy import func, select

from backend.core.clock import Clock
from backend.core.config import NotificationsConfig
from backend.core.events import DEFAULT_SEVERITY, EventKind, Severity
from backend.core.logging import get_logger, redact
from backend.core.resilience import CircuitBreaker
from backend.database.models import Notification
from backend.database.repositories.system import AuditRepository
from backend.database.session import Database
from backend.notifications.channels import Channel, LogChannel, Message, NotificationError

log = get_logger(__name__)

MAX_BODY = 64_000


def _plain(value: Any) -> Any:
    """JSON-safe copy (datetimes and other objects as strings)."""

    def clean(item):
        if isinstance(item, str):
            return redact(item)
        if isinstance(item, list):
            return [clean(entry) for entry in item]
        if isinstance(item, dict):
            return {redact(key): clean(entry) for key, entry in item.items()}
        return item

    return clean(json.loads(json.dumps(value, default=str, allow_nan=False))) if value else {}


def notification_dict(row: Notification) -> dict[str, Any]:
    return {
        "id": row.id,
        "kind": row.kind,
        "severity": row.severity,
        "mode": row.mode,
        "title": row.title,
        "body": row.body,
        "details": row.details or {},
        "dedup_key": row.dedup_key,
        "status": row.status,
        "channels": row.channels or [],
        "reason": row.reason,
        "created_at": row.created_at.isoformat(),
        "sent_at": row.sent_at.isoformat() if row.sent_at else None,
    }


class NotificationService:
    def __init__(
        self,
        db: Database,
        config: NotificationsConfig,
        clock: Clock,
        mode: str,
        channels: list[Channel] | None = None,
        breaker: CircuitBreaker | None = None,
    ):
        self.db = db
        self.config = config
        self.clock = clock
        self.mode = mode
        self.channels = list(channels or [])
        self.log_channel = LogChannel()
        self.breaker = breaker or CircuitBreaker(failure_threshold=3, reset_timeout=300.0)
        self.channel_breakers = {
            channel.name: self.breaker
            if index == 0
            else CircuitBreaker(failure_threshold=3, reset_timeout=300.0)
            for index, channel in enumerate(self.channels)
        }

    @property
    def delivery_channels(self) -> list[str]:
        return [c.name for c in self.channels]

    # -- the sink ---------------------------------------------------------------------

    def emit(
        self,
        kind: EventKind | str,
        title: str,
        body: str,
        *,
        severity: Severity | str | None = None,
        details: dict[str, Any] | None = None,
        dedup_key: str | None = None,
        dedup_forever: bool = False,
        actor: str = "system",
    ) -> dict[str, Any] | None:
        try:
            return self._emit(kind, title, body, severity, details, dedup_key, dedup_forever, actor)
        except Exception:
            log.exception("notification failed", extra={"kind": str(kind)})
            return None

    def _emit(
        self, kind, title, body, severity, details, dedup_key, dedup_forever, actor
    ) -> dict[str, Any]:
        kind = EventKind(kind)
        sev = Severity(severity) if severity is not None else DEFAULT_SEVERITY[kind]
        clean_body = redact(body)
        if len(clean_body) > MAX_BODY:
            clean_body = clean_body[: MAX_BODY - 80] + (
                "\n[Message shortened. Read the full report in Reports.]"
            )
        message = Message(
            kind=kind.value,
            severity=sev.value,
            mode=self.mode,
            title=redact(title)[:200],
            body=clean_body,
            details=_plain(details),
        )
        self.log_channel.send(message)
        now = self.clock.now()
        status, reason, sent_via = self._route(message, sev, dedup_key, now, dedup_forever)
        with self.db.session() as s:
            row = Notification(
                kind=message.kind,
                severity=message.severity,
                mode=self.mode,
                title=message.title,
                body=message.body,
                details=message.details,
                dedup_key=dedup_key[:200] if dedup_key else None,
                status=status,
                channels=sent_via,
                reason=redact(reason)[:2000] if reason else None,
                created_at=now,
                sent_at=now if status == "sent" else None,
            )
            s.add(row)
            s.flush()
            AuditRepository(s).record(
                actor,
                "notification.delivery",
                now,
                "notification",
                row.id,
                {
                    "reason": row.reason or f"{status}: {message.kind}",
                    "status": status,
                    "channels": sent_via,
                    "kind": message.kind,
                },
            )
            return notification_dict(row)

    def _route(
        self, message: Message, sev: Severity, dedup_key: str | None, now, dedup_forever: bool
    ) -> tuple[str, str | None, list[str]]:
        cfg = self.config
        test = message.kind == EventKind.TEST.value
        if not test:
            if not cfg.enabled:
                return "skipped", "notifications are disabled in the trading config", []
            if message.kind in cfg.disabled_kinds:
                return "skipped", f"{message.kind} notifications are disabled", []
            if sev.rank < Severity(cfg.min_severity).rank:
                return "skipped", f"below the minimum severity ({cfg.min_severity})", []
        if not self.channels:
            return "skipped", "no delivery channel configured; connect one in Connections", []
        targets = cfg.routes.get(message.kind)
        channels = [
            channel
            for channel in self.channels
            if test or targets is None or channel.name in targets
        ]
        if not channels:
            return "skipped", "no configured channel selected for this event", []
        with self.db.session() as s:
            if dedup_key and (dedup_forever or cfg.dedup_minutes) and not test:
                previous = select(Notification.id).where(
                    Notification.dedup_key == dedup_key[:200],
                    Notification.status == "sent",
                )
                if not dedup_forever:
                    previous = previous.where(
                        Notification.created_at >= now - timedelta(minutes=cfg.dedup_minutes)
                    )
                earlier = s.scalar(previous.limit(1))
                if earlier is not None:
                    return "suppressed", f"duplicate of notification #{earlier}", []
            if sev is not Severity.CRITICAL:
                sent = s.scalar(
                    select(func.count(Notification.id)).where(
                        Notification.status == "sent",
                        Notification.severity != Severity.CRITICAL.value,
                        Notification.created_at >= now - timedelta(hours=1),
                    )
                )
                if (sent or 0) >= cfg.max_per_hour:
                    return "suppressed", f"rate limit ({cfg.max_per_hour} per hour)", []
        sent_via, errors = [], []
        for channel in channels:
            breaker = self.channel_breakers[channel.name]
            if not breaker.allow():
                errors.append(
                    f"{channel.name}: delivery paused after repeated failures (circuit open)"
                )
                continue
            try:
                channel.send(message)
                sent_via.append(channel.name)
                breaker.record_success()
            except NotificationError as exc:
                breaker.record_failure()
                errors.append(f"{channel.name}: {exc}")
        if sent_via:
            return "sent", "; ".join(errors) or None, sent_via
        log.error("notification not delivered", extra={"errors": "; ".join(errors)})
        return "failed", "; ".join(errors), []

    # -- reading ----------------------------------------------------------------------

    def list(
        self,
        *,
        kind: str | None = None,
        status: str | None = None,
        severity: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        if not 1 <= limit <= 500 or offset < 0:
            raise ValueError("limit must be 1..500 and offset non-negative")
        q = select(Notification)
        if kind:
            q = q.where(Notification.kind == kind)
        if status:
            q = q.where(Notification.status == status)
        if severity:
            q = q.where(Notification.severity == severity)
        q = q.order_by(Notification.id.desc()).limit(limit).offset(offset)
        with self.db.session() as s:
            return [notification_dict(r) for r in s.scalars(q)]

    def status(self) -> dict[str, Any]:
        cfg = self.config
        return {
            "enabled": cfg.enabled,
            "channels": ["log", *self.delivery_channels],
            "email_configured": "email" in self.delivery_channels,
            "min_severity": cfg.min_severity,
            "disabled_kinds": list(cfg.disabled_kinds),
            "dedup_minutes": cfg.dedup_minutes,
            "max_per_hour": cfg.max_per_hour,
            "circuit": self.breaker.state.value,
            "channel_circuits": {
                name: breaker.state.value for name, breaker in self.channel_breakers.items()
            },
            "routes": cfg.routes,
        }
