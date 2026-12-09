"""Bounded paper data recovery using the operator's existing gap reporting service."""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

from sqlalchemy import select

from backend.core.calendar import TradingCalendar
from backend.core.clock import Clock
from backend.core.config import TradingConfig
from backend.core.enums import Capability, IngestionStatus, Timeframe
from backend.core.errors import CapabilityNotSupportedError, RiskControlStateError
from backend.core.events import EventKind, EventSink, safe_emit
from backend.core.logging import get_logger, redact
from backend.data.ingestion import IngestionService
from backend.data.service import MarketDataService
from backend.database.models import SessionWatchlist, Trade
from backend.database.repositories.system import AuditRepository
from backend.database.session import Database

log = get_logger(__name__)


class PaperDataRecovery:
    def __init__(
        self,
        db: Database,
        config: TradingConfig,
        clock: Clock,
        calendar: TradingCalendar,
        ingestion: IngestionService,
        market_data: MarketDataService,
        mode: str,
        events: EventSink | None = None,
    ):
        self.db, self.config, self.clock, self.calendar = db, config, clock, calendar
        self.ingestion, self.market_data, self.mode, self.events = (
            ingestion,
            market_data,
            mode,
            events,
        )

    def require_paper(self) -> None:
        if self.mode != "paper":
            raise RiskControlStateError("Automatic data recovery is paper-only.")

    def symbols(self) -> list[str]:
        day = self.calendar.local_date(self.clock.now())
        with self.db.session() as s:
            row = s.scalar(select(SessionWatchlist).where(SessionWatchlist.session_date == day))
            held = list(
                s.scalars(select(Trade.symbol).where(Trade.mode == "paper", Trade.status == "open"))
            )
            selected = [entry["symbol"] for entry in row.entries] if row else []
        return list(dict.fromkeys([*self.config.universe.all_symbols(), *selected, *held]))

    def repair(self, day: date) -> dict[str, Any]:
        self.require_paper()
        start = day
        for _ in range(self.config.autopilot.gap_lookback_sessions - 1):
            start = self.calendar.previous_session(start)
        start = max(start, date.fromisoformat(self.config.data.history_start))
        end = min(day, self.calendar.last_completed_session(self.clock.now()))
        gaps: dict[str, list[str]] = {}
        attempts: dict[str, int] = {}
        for symbol in self.symbols():
            missing: list[str] = []
            try:
                for attempt in range(self.config.autopilot.gap_backfill_attempts + 1):
                    report = self.market_data.gaps(
                        symbol, Timeframe.DAY_1, self.config.data.bar_adjustment, start, end
                    )
                    missing = report["missing"]
                    if not missing or attempt == self.config.autopilot.gap_backfill_attempts:
                        break
                    attempts[symbol] = attempt + 1
                    self.ingestion.ingest_bars(
                        [symbol],
                        timeframe=Timeframe.DAY_1,
                        start=self.calendar.daily_bar_timestamp(date.fromisoformat(missing[0])),
                        end=self.calendar.session(end).close,
                        mode="full",
                        triggered_by="system",
                    )
                if missing:
                    gaps[symbol] = missing
            except Exception as exc:
                log.exception("paper gap repair failed", extra={"symbol": symbol})
                gaps[symbol] = [f"Gap check or repair failed: {redact(str(exc))[:300]}"]
        details = {
            "reason": "Bounded post-ingestion gap detection/backfill",
            "attempts": attempts,
            "data_gaps": gaps,
            "through_session": end.isoformat(),
        }
        with self.db.session() as s:
            AuditRepository(s).record(
                "system", "autopilot.data_repair", self.clock.now(), details=details
            )
        if gaps:
            safe_emit(
                self.events,
                EventKind.MARKET_DATA_FAILURE,
                "Some paper symbols need more data",
                "Entries are skipped for "
                + ", ".join(sorted(gaps))
                + ". Other symbols and protective exits continue.",
                details=details,
                dedup_key=f"data-gaps:{end}",
            )
        return details

    def ingest(self, kind: str) -> tuple[str, dict[str, Any]]:
        self.require_paper()
        capability = {
            "news": Capability.NEWS,
            "earnings": Capability.EARNINGS,
            "instruments": Capability.INSTRUMENTS,
        }[kind]
        try:
            self.ingestion.registry.get(capability)
        except CapabilityNotSupportedError as exc:
            reason = str(exc)
            with self.db.session() as s:
                AuditRepository(s).record(
                    "system",
                    "autopilot.feed_unavailable",
                    self.clock.now(),
                    details={"feed": kind, "reason": reason},
                )
            safe_emit(
                self.events,
                EventKind.PROVIDER_FAILURE,
                f"{kind.title()} provider not connected",
                reason,
                dedup_key=f"feed-unavailable:{kind}",
            )
            return "partial", {"reason": reason, "provider_configured": False}
        symbols = self.symbols()
        now = self.clock.now()
        if kind == "news":
            result = self.ingestion.ingest_news(
                symbols, start=now - timedelta(days=1), end=now, triggered_by="system"
            )
        elif kind == "earnings":
            day = self.calendar.local_date(now)
            result = self.ingestion.ingest_earnings(
                symbols, start=day, end=day + timedelta(days=35), triggered_by="system"
            )
        else:
            result = self.ingestion.ingest_instruments(symbols, triggered_by="system")
        status = {
            IngestionStatus.SUCCEEDED: "succeeded",
            IngestionStatus.PARTIAL: "partial",
        }.get(result.status, "failed")
        return status, result.summary()
