"""Repositories for ingestion runs, users and the audit log."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from backend.core.enums import IngestionStatus, Role
from backend.database.models import AuditEvent, IngestionRun, Passkey, User

MAX_STORED_ISSUES = 200


class IngestionRunRepository:
    def __init__(self, session: Session):
        self.s = session

    def start(
        self,
        dataset: str,
        provider: str,
        parameters: dict[str, Any],
        triggered_by: str,
        now: datetime,
    ) -> IngestionRun:
        run = IngestionRun(
            dataset=dataset,
            provider=provider,
            status=IngestionStatus.RUNNING.value,
            parameters=parameters,
            rows_received=0,
            rows_inserted=0,
            rows_rejected=0,
            rows_warned=0,
            issues=[],
            triggered_by=triggered_by,
            started_at=now,
        )
        self.s.add(run)
        self.s.flush()
        return run

    def get(self, run_id: int) -> IngestionRun | None:
        return self.s.get(IngestionRun, run_id)

    def list(self, dataset: str | None = None, limit: int = 50) -> list[IngestionRun]:
        q = select(IngestionRun).order_by(IngestionRun.id.desc()).limit(limit)
        if dataset:
            q = q.where(IngestionRun.dataset == dataset)
        return list(self.s.scalars(q))


class UserRepository:
    def __init__(self, session: Session):
        self.s = session

    def get(self, username: str) -> User | None:
        return self.s.scalar(select(User).where(User.username == username))

    def create(
        self, username: str, password_hash: str, role: Role, now: datetime, email: str | None = None
    ) -> User:
        user = User(
            username=username,
            email=email,
            password_hash=password_hash,
            role=role.value,
            is_active=True,
            failed_login_count=0,
            created_at=now,
        )
        self.s.add(user)
        self.s.flush()
        return user

    def list(self) -> list[User]:
        return list(self.s.scalars(select(User).order_by(User.username)))

    def count(self) -> int:
        return int(self.s.scalar(select(func.count()).select_from(User)) or 0)


class PasskeyRepository:
    def __init__(self, session: Session):
        self.s = session

    def for_user(self, user_id: int) -> list[Passkey]:
        return list(
            self.s.scalars(select(Passkey).where(Passkey.user_id == user_id).order_by(Passkey.id))
        )

    def count(self, user_id: int) -> int:
        return int(
            self.s.scalar(
                select(func.count()).select_from(Passkey).where(Passkey.user_id == user_id)
            )
            or 0
        )

    def by_credential(self, credential_id: str) -> Passkey | None:
        return self.s.scalar(select(Passkey).where(Passkey.credential_id == credential_id))


def has_second_factor(session: Session, user: User) -> bool:
    """An authenticator app or at least one passkey is enrolled."""
    return bool(user.mfa_enabled) or PasskeyRepository(session).count(user.id) > 0


class AuditRepository:
    """Append-only. There is intentionally no update or delete method."""

    def __init__(self, session: Session):
        self.s = session

    def record(
        self,
        actor: str,
        action: str,
        now: datetime,
        entity_type: str | None = None,
        entity_id: str | int | None = None,
        details: dict[str, Any] | None = None,
    ) -> AuditEvent:
        event = AuditEvent(
            ts=now,
            actor=actor,
            action=action,
            entity_type=entity_type,
            entity_id=None if entity_id is None else str(entity_id),
            details=details or {},
        )
        self.s.add(event)
        self.s.flush()
        return event

    def count_action_between(self, action: str, start: datetime, end: datetime) -> int:
        q = select(func.count(AuditEvent.id)).where(
            AuditEvent.action == action, AuditEvent.ts >= start, AuditEvent.ts < end
        )
        return int(self.s.scalar(q) or 0)

    def list(
        self, action: str | None = None, actor: str | None = None, limit: int = 100
    ) -> list[AuditEvent]:
        q = select(AuditEvent).order_by(AuditEvent.id.desc()).limit(limit)
        if action:
            q = q.where(AuditEvent.action == action)
        if actor:
            q = q.where(AuditEvent.actor == actor)
        return list(self.s.scalars(q))
