"""Resumable non-secret setup progress, not authorization to start trading."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from sqlalchemy import update
from sqlalchemy.exc import IntegrityError

from backend.core.clock import Clock
from backend.core.errors import LockNotAcquiredError, RiskControlStateError
from backend.core.logging import redact
from backend.database.models import SetupState
from backend.database.repositories.system import AuditRepository
from backend.database.session import Database

SetupSection = Literal["mfa", "broker", "providers", "notifications", "risk", "strategies"]
SECTIONS = frozenset({"mfa", "broker", "providers", "notifications", "risk", "strategies"})
OPTIONAL_SECTIONS = frozenset({"mfa", "providers", "notifications"})
SETUP_REQUIRED = "Finish the setup checklist before starting paper entries. Exits remain managed."


@dataclass(frozen=True)
class SetupProgress:
    version: int
    progress: dict[str, bool]
    completed_at: datetime | None


class SetupProgressService:
    def __init__(self, db: Database, clock: Clock, mode: str):
        self.db, self.clock, self.mode = db, clock, mode

    def status(self) -> SetupProgress:
        with self.db.session() as s:
            row = s.get(SetupState, 1)
            if row is None:
                return SetupProgress(0, {}, None)
            if (
                not isinstance(row.progress, dict)
                or not set(row.progress) <= SECTIONS
                or any(not isinstance(value, bool) for value in row.progress.values())
            ):
                raise RiskControlStateError("Setup progress is unreadable. Review System Health.")
            return SetupProgress(row.version, dict(row.progress), row.completed_at)

    def acknowledge(
        self,
        section: SetupSection,
        *,
        skipped: bool,
        expected_version: int,
        actor: str,
        reason: str,
    ) -> SetupProgress:
        """Record acknowledgement only; completion must independently verify real readiness."""
        if self.mode != "paper":
            raise RiskControlStateError("First-run setup is available only in paper mode.")
        if section not in SECTIONS or not isinstance(skipped, bool):
            raise ValueError("Choose a valid setup step.")
        if skipped and section not in OPTIONAL_SECTIONS:
            raise ValueError("This setup step cannot be skipped.")
        if expected_version < 0 or actor == "system" or not actor.strip() or len(actor) > 64:
            raise ValueError("A human operator and the current setup version are required.")
        text = redact(reason.strip())
        if not 3 <= len(text) <= 500:
            raise ValueError("Give a reason between 3 and 500 characters.")
        now, version = self.clock.now(), expected_version + 1
        try:
            with self.db.session() as s:
                if expected_version == 0:
                    progress = {section: skipped}
                    s.add(
                        SetupState(
                            id=1,
                            version=version,
                            progress=progress,
                            updated_at=now,
                            updated_by=actor,
                        )
                    )
                else:
                    previous = s.execute(
                        update(SetupState)
                        .where(
                            SetupState.id == 1,
                            SetupState.version == expected_version,
                            SetupState.completed_at.is_(None),
                        )
                        .values(version=version, updated_at=now, updated_by=actor)
                        .returning(SetupState.progress)
                    ).scalar_one_or_none()
                    if previous is None:
                        raise LockNotAcquiredError("Setup changed. Refresh before continuing.")
                    progress = {**previous, section: skipped}
                    s.execute(
                        update(SetupState).where(SetupState.id == 1).values(progress=progress)
                    )
                AuditRepository(s).record(
                    actor,
                    "setup.step_acknowledged",
                    now,
                    "setup",
                    1,
                    {"reason": text, "step": section, "skipped": skipped, "version": version},
                )
            return SetupProgress(version, progress, None)
        except IntegrityError:
            raise LockNotAcquiredError("Setup changed. Refresh before continuing.") from None
