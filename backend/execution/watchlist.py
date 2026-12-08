"""Freeze prior-session scanner evidence into paper watchlists; no order/risk access."""

from __future__ import annotations

from contextlib import nullcontext
from datetime import date
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.core.calendar import TradingCalendar
from backend.core.clock import Clock
from backend.core.config import LoadedTradingConfig, ScannerConfig
from backend.core.errors import RiskControlStateError
from backend.core.events import EventKind, EventSink, Severity, safe_emit
from backend.core.provenance import json_document
from backend.database.models import (
    EarningsEvent,
    Instrument,
    ScannerCandidate,
    ScannerEvaluation,
    ScannerRun,
    ScannerSettings,
    SessionWatchlist,
)
from backend.database.repositories.system import AuditRepository
from backend.database.repositories.upsert import bulk_upsert
from backend.database.session import Database


def watchlist_dict(row: SessionWatchlist) -> dict[str, Any]:
    return json_document(
        {
            "id": row.id,
            "session_date": row.session_date,
            "universe_mode": row.universe_mode,
            "scanner_run_id": row.scanner_run_id,
            "entries": row.entries,
            "config_sha256": row.config_sha256,
            "details": row.details,
            "created_at": row.created_at,
        }
    )


class PaperWatchlists:
    def __init__(
        self,
        db: Database,
        trading: LoadedTradingConfig,
        clock: Clock,
        calendar: TradingCalendar,
        mode: str,
        *,
        events: EventSink | None = None,
    ):
        self.db, self.trading, self.clock, self.calendar = db, trading, clock, calendar
        self.mode, self.events = mode, events

    def get(self, day: date) -> dict[str, Any] | None:
        with self.db.session() as s:
            row = s.scalar(select(SessionWatchlist).where(SessionWatchlist.session_date == day))
            return watchlist_dict(row) if row is not None else None

    def _select(self, s: Session, day: date) -> dict[str, Any]:
        cfg = self.trading.config
        mode = cfg.autopilot.universe_mode
        prior = self.calendar.previous_session(day)
        cutoff = min(self.clock.now(), self.calendar.session(day).open)
        scan = (
            s.scalar(
                select(ScannerRun)
                .where(
                    ScannerRun.session_date == prior,
                    ScannerRun.status.in_(("succeeded", "partial")),
                    ScannerRun.as_of <= cutoff,
                    ScannerRun.finished_at <= cutoff,
                    ScannerRun.as_of >= self.calendar.session(prior).close,
                )
                .order_by(ScannerRun.finished_at.desc(), ScannerRun.id.desc())
                .limit(1)
            )
            if mode != "static"
            else None
        )
        setting = s.scalar(select(ScannerSettings).order_by(ScannerSettings.id.desc()).limit(1))
        scanner = ScannerConfig.model_validate(setting.config) if setting else cfg.scanner
        fallback = mode != "static" and scan is None
        selected: dict[str, dict[str, Any]] = {}
        if mode in ("static", "both") or fallback:
            selected = {
                symbol: {"symbol": symbol, "source": "static", "scanner_candidate_id": None}
                for symbol in cfg.universe.symbols
            }
        exclusions: dict[str, str] = {}
        count = 0
        if scan is not None:
            candidates = list(
                s.scalars(
                    select(ScannerCandidate)
                    .where(ScannerCandidate.run_id == scan.id)
                    .order_by(ScannerCandidate.rank, ScannerCandidate.id)
                )
            )
            symbols = [candidate.symbol for candidate in candidates]
            evaluations = {
                e.symbol: e
                for e in s.scalars(
                    select(ScannerEvaluation).where(
                        ScannerEvaluation.run_id == scan.id, ScannerEvaluation.symbol.in_(symbols)
                    )
                )
            }
            instruments = {
                i.symbol: i
                for i in s.scalars(select(Instrument).where(Instrument.symbol.in_(symbols)))
            }
            for candidate in candidates:
                if count >= cfg.autopilot.max_scanner_symbols:
                    break
                reason = None
                evaluation = evaluations.get(candidate.symbol)
                listing = evaluation.snapshot.get("listing", {}) if evaluation else {}
                instrument = instruments.get(candidate.symbol)
                if candidate.score < scanner.min_score:
                    reason = "Scanner score is below the current minimum."
                elif not evaluation or evaluation.status != "published":
                    reason = "Published scanner eligibility evidence is missing."
                elif listing.get("tradable") is not True or listing.get("halted") is True:
                    reason = "Explicit tradability is missing or the asset is halted."
                elif (
                    instrument is None
                    or not instrument.is_active
                    or (instrument.delisted_date is not None and instrument.delisted_date <= day)
                ):
                    reason = "The instrument is inactive, delisted or missing."
                elif self.calendar.local_date(candidate.bar_ts) != prior:
                    reason = "The candidate does not use the prior session's daily bar."
                else:
                    upcoming = s.scalars(
                        select(EarningsEvent).where(
                            EarningsEvent.instrument_id == instrument.id,
                            EarningsEvent.report_date >= day,
                            EarningsEvent.ingested_at <= self.clock.now(),
                            EarningsEvent.updated_at <= self.clock.now(),
                        )
                    )
                    dates = [event.report_date for event in upcoming]
                    report_date = candidate.earnings.get("next_report_date")
                    if report_date is not None and date.fromisoformat(report_date) >= day:
                        dates.append(date.fromisoformat(report_date))
                    until = candidate.earnings.get("sessions_until")
                    if (
                        (
                            until is not None
                            and 0 <= until <= scanner.exclude_earnings_within_sessions
                        )
                        or any(
                            len(self.calendar.sessions(day, event_day))
                            <= scanner.exclude_earnings_within_sessions
                            for event_day in dates
                        )
                        or "earnings_soon" in evaluation.snapshot.get("reasons", [])
                    ):
                        reason = "Upcoming earnings exclude this symbol from entries."
                if reason is not None:
                    exclusions[candidate.symbol] = reason
                    continue
                source = "both" if candidate.symbol in selected else "scanner"
                selected[candidate.symbol] = {
                    "symbol": candidate.symbol,
                    "source": source,
                    "scanner_run_id": scan.id,
                    "scanner_candidate_id": candidate.id,
                    "scanner_rank": candidate.rank,
                    "scanner_score": candidate.score,
                    "scanner_strategy": candidate.strategy,
                }
                count += 1
        reason = (
            f"No completed scan for prior session {prior} was available before this "
            "session opened. Using the static universe; no stale scan is used."
            if fallback
            else "Static universe selected."
            if mode == "static"
            else f"Prior-session scan #{scan.id}; only score-qualified, explicitly tradable "
            "candidates without earnings exclusions are added."
        )
        return {
            "session_date": day,
            "universe_mode": mode,
            "scanner_run_id": scan.id if scan else None,
            "entries": list(selected.values()),
            "config_sha256": self.trading.sha256,
            "details": {
                "reason": reason,
                "fallback": fallback,
                "prior_session": prior.isoformat(),
                "min_score": scanner.min_score,
                "scanner_settings_id": setting.id if setting else None,
                "max_scanner_symbols": cfg.autopilot.max_scanner_symbols,
                "scanner_symbols": count,
                "exclusions": exclusions,
            },
            "created_at": self.clock.now(),
        }

    def preview(self, day: date, *, session: Session | None = None) -> dict[str, Any]:
        if self.mode != "paper":
            raise RiskControlStateError("Automatic session watchlists are paper-only.")
        if not self.calendar.is_session(day):
            raise ValueError("A watchlist requires a trading session.")
        with self.db.session() if session is None else nullcontext(session) as s:
            row = s.scalar(select(SessionWatchlist).where(SessionWatchlist.session_date == day))
            return json_document(
                {**watchlist_dict(row), "frozen": True}
                if row is not None
                else {**self._select(s, day), "frozen": False}
            )

    def snapshot(self, day: date) -> dict[str, Any]:
        if self.mode != "paper":
            raise RiskControlStateError("Automatic session watchlists are paper-only.")
        if not self.calendar.is_session(day):
            raise ValueError("A watchlist requires a trading session.")
        with self.db.session() as s:
            existing = s.scalar(
                select(SessionWatchlist).where(SessionWatchlist.session_date == day)
            )
            if existing is not None:
                return watchlist_dict(existing)
            values = self._select(s, day)
            inserted = bulk_upsert(s, SessionWatchlist.__table__, [values], ["session_date"])
            row = s.scalar(select(SessionWatchlist).where(SessionWatchlist.session_date == day))
            assert row is not None
            result = watchlist_dict(row)
            if inserted:
                AuditRepository(s).record(
                    "system",
                    "autopilot.watchlist_snapshotted",
                    self.clock.now(),
                    "session_watchlist",
                    row.id,
                    {"reason": row.details["reason"], "snapshot": result},
                )
        if inserted and result["details"]["fallback"]:
            safe_emit(
                self.events,
                EventKind.AUTOPILOT,
                "Paper watchlist uses the static fallback",
                result["details"]["reason"],
                severity=Severity.WARNING,
                dedup_key=f"watchlist-fallback:{day}",
            )
        return result
