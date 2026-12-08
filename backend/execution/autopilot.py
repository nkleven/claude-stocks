"""Paper-only entry controls. This module cannot submit orders or change risk controls."""

from __future__ import annotations

from contextlib import nullcontext
from dataclasses import asdict
from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.core.calendar import TradingCalendar
from backend.core.clock import Clock
from backend.core.config import LoadedTradingConfig
from backend.core.errors import RiskControlStateError
from backend.core.events import EventKind, EventSink, Severity, safe_emit
from backend.core.logging import redact
from backend.core.setup import SETUP_REQUIRED
from backend.database.models import AutopilotState, RiskState, SetupState
from backend.database.repositories.paper_runs import pending_reset
from backend.database.repositories.system import AuditRepository
from backend.database.repositories.upsert import bulk_upsert
from backend.database.session import Database
from backend.execution.schedule import WorkerSchedule


class AutopilotService:
    def __init__(
        self,
        db: Database,
        trading: LoadedTradingConfig,
        clock: Clock,
        calendar: TradingCalendar,
        mode: str,
        *,
        enabled: bool = True,
        events: EventSink | None = None,
    ):
        self.db, self.clock, self.calendar, self.mode = db, clock, calendar, mode
        self.enabled = enabled
        self.events = events
        self.schedule = WorkerSchedule(db, trading.config, calendar, mode)

    def require_paper(self) -> None:
        if self.mode != "paper":
            raise RiskControlStateError("Autopilot controls are available only in paper mode.")
        if not self.enabled:
            raise RiskControlStateError("Connect a paper broker before starting the autopilot.")

    @staticmethod
    def _halt_reason(s: Session) -> str | None:
        risk = s.get(RiskState, 1)
        if risk is not None and risk.kill_switch:
            return f"Kill switch is on: {risk.kill_switch_reason}. An administrator must review it."
        if risk is not None and risk.halted:
            return f"Risk halt: {risk.halt_reason}. An administrator must review it."
        return None

    @staticmethod
    def _reset_reason(s: Session) -> str | None:
        reset = pending_reset(s)
        return (
            f"Paper reset {reset.id} is unfinished. Retry it in Settings before resuming entries."
            if reset is not None
            else None
        )

    @staticmethod
    def _setup_reason(s: Session) -> str | None:
        setup = s.get(SetupState, 1)
        return SETUP_REQUIRED if setup is None or setup.completed_at is None else None

    def _ensure(self, s: Session) -> AutopilotState:
        now = self.clock.now()
        setup = self._setup_reason(s)
        reason = setup or "Paper autopilot started; every order still requires risk approval."
        state = "paused" if setup else "running"
        inserted = bulk_upsert(
            s,
            AutopilotState.__table__,
            [
                {
                    "id": 1,
                    "state": state,
                    "desired_state": state,
                    "reason": reason,
                    "desired_reason": reason,
                    "broker_paused": False,
                    "broker_reason": None,
                    "updated_at": now,
                    "updated_by": "system",
                }
            ],
            ["id"],
        )
        row = s.scalar(select(AutopilotState).where(AutopilotState.id == 1).with_for_update())
        assert row is not None
        if inserted:
            AuditRepository(s).record(
                "system",
                "autopilot.initialized" if setup else "autopilot.started",
                now,
                "autopilot",
                1,
                {"reason": reason},
            )
        return row

    def _sync(self, s: Session, row: AutopilotState, actor: str) -> None:
        halt = self._halt_reason(s)
        state, reason = ("halted", halt) if halt else (row.desired_state, row.desired_reason)
        if not halt and row.broker_paused and row.desired_state == "running":
            state, reason = "paused", row.broker_reason
        reset = self._reset_reason(s)
        if not halt and reset:
            state, reason = "paused", reset
        if not halt and (setup := self._setup_reason(s)):
            state, reason = "paused", setup
        if (row.state, row.reason) != (state, reason):
            before = row.state
            row.state, row.reason = state, reason
            row.updated_at, row.updated_by = self.clock.now(), actor
            AuditRepository(s).record(
                actor,
                "autopilot.state_changed",
                self.clock.now(),
                "autopilot",
                1,
                {"from": before, "to": state, "reason": reason},
            )

    def sync(self) -> None:
        self.require_paper()
        with self.db.session() as s:
            self._sync(s, self._ensure(s), "system")

    def broker_health(self, *, clean: bool, failed: bool, reason: str) -> None:
        """Only a clean reconciliation releases an automatic broker suspension."""
        self.require_paper()
        reason = redact(reason)[:500]
        if not clean and not failed:
            return
        with self.db.session() as s:
            row = self._ensure(s)
            paused = not clean
            if row.broker_paused == paused:
                return
            row.broker_paused = paused
            row.broker_reason = redact(reason)[:500] if paused else None
            action = "autopilot.broker_paused" if paused else "autopilot.broker_recovered"
            AuditRepository(s).record(
                "system", action, self.clock.now(), "autopilot", 1, {"reason": reason}
            )
            self._sync(s, row, "system")
        safe_emit(
            self.events,
            EventKind.AUTOPILOT,
            "Paper entries paused: broker unavailable" if paused else "Paper broker recovered",
            reason
            + (
                " Existing broker stops remain. Entries resume only after a clean reconciliation."
                if paused
                else " A requested manual pause, risk halt or kill switch still applies."
            ),
            severity=Severity.WARNING if paused else Severity.INFO,
            dedup_key=action,
        )

    def stopped(self) -> None:
        """Record a clean leader shutdown without changing the requested state."""
        self.require_paper()
        with self.db.session() as s:
            row = self._ensure(s)
            before = row.state
            row.state = "stopped"
            row.reason = "The paper worker stopped cleanly; protective broker stops remain."
            row.updated_at, row.updated_by = self.clock.now(), "system"
            AuditRepository(s).record(
                "system",
                "autopilot.stopped",
                self.clock.now(),
                "autopilot",
                1,
                {"from": before, "to": "stopped", "reason": row.reason},
            )

    def change(
        self,
        state: Literal["paused", "running"],
        actor: str,
        reason: str,
        *,
        session: Session | None = None,
    ) -> None:
        self.require_paper()
        reason = redact(reason.strip())
        if not 3 <= len(reason) <= 500:
            raise ValueError("Give a reason between 3 and 500 characters.")
        with nullcontext(session) if session is not None else self.db.session() as s:
            if state == "running" and (setup := self._setup_reason(s)):
                raise RiskControlStateError(setup)
            if state == "running" and self._reset_reason(s):
                raise RiskControlStateError(self._reset_reason(s))
            if state == "running" and self._halt_reason(s):
                raise RiskControlStateError(
                    "Resume cannot clear a risk halt or the kill switch. Ask an administrator "
                    "to review the Risk page first."
                )
            row = self._ensure(s)
            before = row.desired_state
            row.desired_state, row.desired_reason = state, reason
            self._sync(s, row, actor)
            AuditRepository(s).record(
                actor,
                "autopilot.paused" if state == "paused" else "autopilot.resumed",
                self.clock.now(),
                "autopilot",
                1,
                {"from": before, "to": state, "reason": reason},
            )

    def entry_block_reason(self) -> str | None:
        self.require_paper()
        with self.db.session() as s:
            if reason := self._setup_reason(s):
                return reason
            if reason := self._reset_reason(s):
                return reason
            row = s.get(AutopilotState, 1)
            if row is not None and row.broker_paused:
                return f"Broker recovery pause: {row.broker_reason}"
            if row is not None and row.desired_state != "running":
                return f"Autopilot is {row.desired_state}: {row.desired_reason}"
        return None

    def status(self) -> dict[str, Any]:
        now = self.clock.now()
        with self.db.session() as s:
            row = s.get(AutopilotState, 1)
            risk = s.get(RiskState, 1)
            halt = self._halt_reason(s)
            state, reason = "stopped", "The paper worker has not started yet."
            if self.mode != "paper":
                reason = "Autopilot is paper-only and does not run in this trading mode."
            elif not self.enabled:
                reason = "Connect a paper broker before starting the autopilot."
            elif halt:
                state, reason = "halted", halt
            elif row is not None:
                state, reason = (
                    ("stopped", row.reason)
                    if row.state == "stopped"
                    else (row.desired_state, row.desired_reason)
                )
                if state == "running" and row.broker_paused:
                    state, reason = "paused", row.broker_reason
            if self.mode == "paper" and not halt and (reset := self._reset_reason(s)):
                state, reason = "paused", reset
            if (
                self.mode == "paper"
                and self.enabled
                and not halt
                and (setup := self._setup_reason(s))
            ):
                state, reason = "paused", setup
            out = {
                "mode": self.mode,
                "state": state,
                "reason": reason,
                "desired_state": row.desired_state if row and self.mode == "paper" else "stopped",
                "updated_at": row.updated_at if row and self.mode == "paper" else None,
                "updated_by": row.updated_by if row and self.mode == "paper" else None,
                "entries_allowed": state == "running",
                "exits_allowed": self.mode == "paper"
                and self.enabled
                and not (risk is not None and risk.kill_switch),
                "market_clock": asdict(self.calendar.clock(now)),
            }
        out.update(self.schedule.preview(now))
        if self.mode != "paper" or not self.enabled:
            out["next_job"] = None
        return out
