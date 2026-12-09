"""Shared worker timing and read-only schedule previews (NYSE time, including early closes)."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from datetime import time as dtime
from typing import Any

from backend.core.calendar import NY, TradingCalendar
from backend.core.clock import ensure_utc
from backend.core.config import TradingConfig
from backend.database.repositories.trading import ReconciliationRepository, WorkerRunRepository
from backend.database.session import Database

RETRY_AFTER = timedelta(minutes=5)
RECONCILE_BEFORE_OPEN = timedelta(minutes=30)
RECONCILE_AFTER_CLOSE = timedelta(minutes=90)
JOB_KINDS = (
    "trading_cycle",
    "ingestion",
    "market_analysis",
    "daily_report",
    "news",
    "earnings",
    "instruments",
    "model_maintenance",
)


class WorkerSchedule:
    def __init__(self, db: Database, config: TradingConfig, calendar: TradingCalendar, mode: str):
        self.db, self.config, self.calendar, self.mode = db, config, calendar, mode

    @staticmethod
    def at(d: date, hhmm: str) -> datetime:
        h, m = (int(x) for x in hhmm.split(":"))
        return ensure_utc(datetime.combine(d, dtime(h, m), tzinfo=NY))

    def window(self, d: date) -> tuple[datetime | None, datetime | None]:
        if not self.calendar.is_session(d):
            return None, None
        session = self.calendar.session(d)
        sched = self.config.schedule
        return (
            max(self.at(d, sched.trading_window_start), session.open),
            min(self.at(d, sched.trading_window_end), session.close),
        )

    def slot(self, now: datetime) -> datetime | None:
        now = ensure_utc(now)
        start, end = self.window(self.calendar.local_date(now))
        if start is None or end is None or not (start <= now <= end):
            return None
        step = timedelta(minutes=self.config.schedule.signal_interval_minutes)
        return start + ((now - start) // step) * step

    def maintenance_slot(self, d: date) -> datetime:
        week = d - timedelta(days=d.weekday())
        first = self.calendar.next_session(week, inclusive=True)
        return self.maintenance_ready(first)

    def maintenance_ready(self, d: date) -> datetime:
        return max(
            self.at(d, "18:15"),
            self.at(d, self.config.schedule.daily_ingestion_time) + timedelta(minutes=30),
            self.at(d, self.config.schedule.daily_report_time) + timedelta(minutes=30),
            self.calendar.session(d).close + timedelta(minutes=90),
        )

    def ready_at(self, kind: str, slot: datetime) -> datetime | None:
        """None for a completed slot; otherwise its initial or retry time."""
        with self.db.session() as s:
            repo = WorkerRunRepository(s)
            if repo.done(self.mode, kind, slot) is not None:
                return None
            last = repo.latest(self.mode, kind)
            if last is not None and last.slot == slot:
                if (
                    kind == "market_analysis"
                    and last.finished_at is not None
                    and last.summary.get("scanner_status") == "failed"
                ):
                    return None
                return max(slot, last.started_at + RETRY_AFTER)
        return slot

    def due(self, kind: str, slot: datetime, now: datetime) -> bool:
        ready = self.ready_at(kind, slot)
        return ready is not None and ready <= now

    def reconcile_at(self, now: datetime) -> datetime:
        d = self.calendar.local_date(now)
        if self.calendar.is_session(d):
            session = self.calendar.session(d)
            if now <= session.close + RECONCILE_AFTER_CLOSE:
                return max(now, session.open - RECONCILE_BEFORE_OPEN)
        nxt = self.calendar.next_session(d)
        return self.calendar.session(nxt).open - RECONCILE_BEFORE_OPEN

    def reconcile_due(self, now: datetime, *, started: bool) -> bool:
        if not started:
            return True
        if self.reconcile_at(now) != now:
            return False
        with self.db.session() as s:
            last = ReconciliationRepository(s).latest(self.mode)
            interval = timedelta(minutes=self.config.execution.reconcile_interval_minutes)
            return last is None or now - last.started_at >= interval

    def preview(
        self, now: datetime, *, analysis_enabled: bool = True, feeds_enabled: bool = True
    ) -> dict[str, Any]:
        """The next scheduled job, not a guarantee that dependencies will be healthy."""
        now = ensure_utc(now)
        with self.db.session() as s:
            repo = WorkerRunRepository(s)
            last_runs = {}
            for kind in JOB_KINDS:
                row = repo.latest(self.mode, kind)
                last_runs[kind] = (
                    {
                        "id": row.id,
                        "status": row.status,
                        "slot": row.slot,
                        "started_at": row.started_at,
                        "finished_at": row.finished_at,
                        "error": row.error,
                    }
                    if row is not None
                    else None
                )
            rec = ReconciliationRepository(s).latest(self.mode)
            last_runs["reconciliation"] = (
                {
                    "id": rec.id,
                    "status": rec.status,
                    "started_at": rec.started_at,
                    "finished_at": rec.finished_at,
                    "error": rec.error,
                }
                if rec is not None
                else None
            )
            rec_at = (
                now
                if rec is None
                else self.reconcile_at(
                    max(
                        now,
                        rec.started_at
                        + timedelta(minutes=self.config.execution.reconcile_interval_minutes),
                    )
                )
            )
        candidates: list[tuple[datetime, int, str]] = [(rec_at, 1, "reconciliation")]
        d = self.calendar.local_date(now)
        step = timedelta(minutes=self.config.schedule.signal_interval_minutes)
        if self.mode == "paper" and self.config.ai.weekly_maintenance_enabled:
            day = d if self.calendar.is_session(d) else self.calendar.next_session(d)
            weekly_slot = self.maintenance_slot(day)
            ready = self.ready_at("model_maintenance", weekly_slot)
            if ready is None:
                week = day - timedelta(days=day.weekday())
                day = self.calendar.next_session(week + timedelta(days=7), inclusive=True)
                ready = self.maintenance_slot(day)
            candidates.append(
                (max(now, ready, self.maintenance_ready(day)), 5, "model_maintenance")
            )
        if self.mode == "paper" and feeds_enabled:
            current_slot = self.slot(now)
            if current_slot is not None:
                ready = self.ready_at("news", current_slot)
                if ready is not None:
                    candidates.append((max(now, ready), -1, "news"))
            week = d - timedelta(days=d.weekday())
            weekly_slot = self.at(self.calendar.next_session(week, inclusive=True), "09:00")
            for kind in ("earnings", "instruments"):
                ready = self.ready_at(kind, weekly_slot)
                if ready is not None and self.calendar.is_session(d):
                    candidates.append((max(now, ready), 2, kind))
                elif ready is None:
                    nxt = self.calendar.next_session(week + timedelta(days=7), inclusive=True)
                    candidates.append((self.at(nxt, "09:00"), 2, kind))
        for session_date in (d, self.calendar.next_session(d)):
            if not self.calendar.is_session(session_date):
                continue
            start, end = self.window(session_date)
            assert start is not None and end is not None
            slot = self.slot(now) if session_date == d else None
            slot = slot or start
            while slot <= end:
                ready = self.ready_at("trading_cycle", slot)
                if ready is not None and max(now, ready) <= end and slot + step > now:
                    candidates.append((max(now, ready), 0, "trading_cycle"))
                    break
                slot += step
            for kind, hhmm, priority in (
                ("ingestion", self.config.schedule.daily_ingestion_time, 2),
                ("market_analysis", self.config.schedule.daily_ingestion_time, 3),
                ("daily_report", self.config.schedule.daily_report_time, 4),
            ):
                if kind == "market_analysis" and not analysis_enabled:
                    continue
                ready = self.ready_at(kind, self.at(session_date, hhmm))
                if ready is not None:
                    if kind == "market_analysis":
                        ready = max(ready, self.calendar.session(session_date).close)
                        ingestion_ready = self.ready_at(
                            "ingestion",
                            self.at(session_date, self.config.schedule.daily_ingestion_time),
                        )
                        if ingestion_ready is not None:
                            ready = max(ready, ingestion_ready)
                    candidates.append((max(now, ready), priority, kind))
        at, _, kind = min(candidates)
        return {"next_job": {"kind": kind, "scheduled_at": at}, "last_runs": last_runs}
