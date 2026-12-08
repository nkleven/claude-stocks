"""Fence stale paper service bundles without inspecting secrets or changing risk controls."""

from __future__ import annotations

from sqlalchemy import select

from backend.core.clock import Clock
from backend.core.errors import RiskControlStateError
from backend.database.models import PlatformSecret
from backend.database.repositories.system import AuditRepository
from backend.database.session import Database


class PaperConnectionFence:
    def __init__(self, db: Database, clock: Clock, mode: str, version: int):
        self.db, self.clock, self.mode, self.version = db, clock, mode, version

    def require_current(self) -> None:
        if self.mode != "paper":
            return
        reason = "The paper connection changed. Refresh before using this account again."
        with self.db.session() as s:
            current = (
                s.scalar(
                    select(PlatformSecret.version).where(PlatformSecret.name == "paper-broker")
                )
                or 0
            )
            if current == self.version:
                return
            AuditRepository(s).record(
                "system",
                "credentials.stale_operation_blocked",
                self.clock.now(),
                "platform_credential",
                "paper-broker",
                {"reason": reason, "loaded_version": self.version, "active_version": current},
            )
        raise RiskControlStateError(reason)
