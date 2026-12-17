"""The scheduled worker. One process holds the leader lock and runs the day:

* at start: a reconciliation (settles anything a crash left unsettled);
* every ``schedule.signal_interval_minutes`` inside the trading window: a
  trading cycle (reconcile -> signals -> risk -> orders -> reconcile) for that
  slot, once;
* every ``execution.reconcile_interval_minutes`` around the session: a
  reconciliation (fills, trades, account snapshot and automatic halts);
* after ``schedule.daily_ingestion_time``: daily bars for the universe, once per
  session;
* once that ingestion has completed: market analysis (record the session's
  regime, run the scanner), once per session;
* after ``schedule.daily_report_time``: the daily report, once per session;
* paper only: a catch-up of the latest completed session's ingestion (and, before
  the next open, its market analysis) when that slot never ran and its bars are
  missing, so a fresh setup can trade the very next session.

Every job is recorded (``worker_runs`` / ``reconciliations``) and a job that
completed for its slot is not run again, so a restarted worker picks up where
the last one stopped. Failed jobs are retried after ``RETRY_AFTER``, except a
completed failed scanner evaluation (which requires an explicit rerun). Orders are
sent only while this process holds the leader lock; losing it stops submissions
at once (the cycle's ``can_submit`` check).
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import func, select

from backend.core.calendar import TradingCalendar
from backend.core.clock import Clock
from backend.core.config import LoadedTradingConfig
from backend.core.enums import Capability, IngestionStatus, Timeframe
from backend.core.errors import (
    CapabilityNotSupportedError,
    ConfigurationError,
    LockNotAcquiredError,
)
from backend.core.events import EventKind, EventSink, safe_emit
from backend.core.leader import LeaderLock
from backend.core.logging import get_logger, redact
from backend.data.ingestion import IngestionService
from backend.database.models import Instrument, PriceBar
from backend.database.repositories.paper_runs import active_run_id
from backend.database.repositories.system import AuditRepository
from backend.database.repositories.trading import WorkerRunRepository
from backend.database.session import Database
from backend.execution.model_maintenance import PaperModelMaintenance
from backend.execution.operator_health import publish_worker_progress
from backend.execution.recovery import PaperDataRecovery
from backend.execution.reports import (
    DailyReporter,
    PeriodReporter,
    period_bounds,
    period_summary_text,
    summary_text,
)
from backend.execution.schedule import RETRY_AFTER, WorkerSchedule
from backend.execution.service import TradingService

if TYPE_CHECKING:
    from backend.ai.service import AIService
    from backend.container import AppContainer
    from backend.strategies.claude_trader.service import ClaudeTraderService

log = get_logger(__name__)


class TradingWorker:
    def __init__(
        self,
        *,
        db: Database,
        trading_config: LoadedTradingConfig,
        clock: Clock,
        calendar: TradingCalendar,
        trading: TradingService | None,
        ingestion: IngestionService,
        reporter: DailyReporter,
        leader: LeaderLock,
        poll_seconds: float = 15.0,
        events: EventSink | None = None,
        regime: Any = None,
        scanner: Any = None,
        monitor: Any = None,
        heartbeat: Any = None,
        recovery: PaperDataRecovery | None = None,
        reload_config: Callable[[], AppContainer] | None = None,
        allow_unconfigured_paper: bool = False,
        ai: AIService | None = None,
        claude_trader: ClaudeTraderService | None = None,
    ):
        if allow_unconfigured_paper and trading is not None and trading.mode != "paper":
            raise ConfigurationError("Setup-waiting workers are paper-only.")
        if trading is None and (not allow_unconfigured_paper or reload_config is None):
            raise ConfigurationError("An unconfigured paper worker needs a hot runtime connection.")
        self.db = db
        self.config = trading_config.config
        self.config_sha256 = trading_config.sha256
        self.clock = clock
        self.calendar = calendar
        self._trading = trading
        self.ingestion = ingestion
        self.reporter = reporter
        self.leader = leader
        self.mode = trading.mode if trading is not None else "paper"
        self.schedule = WorkerSchedule(db, self.config, calendar, self.mode)
        self.poll_seconds = poll_seconds
        self.events = events
        self.regime = regime
        self.scanner = scanner
        self.monitor = monitor
        self.ai = ai
        # Paper-only Claude decision step (after the scanner). Only a worker built
        # with it calls the API; replays and tools never do.
        self.claude_trader = claude_trader
        self.heartbeat = heartbeat  # WorkerHeartbeat: progress marks for the health endpoint
        self.recovery = recovery
        self.external_heartbeat = None
        self._started = False
        self.reload_config = reload_config
        self._waiting_for_setup = False

    @property
    def trading(self) -> TradingService:
        if self._trading is None:
            raise ConfigurationError("Connect a paper broker in Setup before trading.")
        return self._trading

    def _refresh_config(self) -> None:
        if self.mode != "paper" or self.reload_config is None:
            return
        c = self.reload_config()
        if c.settings.trading_mode.value != "paper" or (
            c.trader is not None and c.trader.mode != "paper"
        ):
            raise ConfigurationError("Hot connections require paper mode.")
        if c.trader is self._trading:
            return
        previous = self._trading
        self.config, self._trading = c.trading.config, c.trader
        if (
            previous is None
            or c.trader is None
            or previous.connection_fence.version != c.trader.connection_fence.version
        ):
            self._started = False
        self.config_sha256 = c.trading.sha256
        self.schedule = WorkerSchedule(self.db, self.config, self.calendar, self.mode)
        self.ingestion, self.reporter, self.events = c.ingestion, c.reports, c.notifications
        self.regime, self.scanner, self.monitor = c.regime, c.scanner, c.monitor
        self.ai = c.ai
        if self.claude_trader is not None:
            self.claude_trader = c.claude_trader
        self.recovery = PaperDataRecovery(
            self.db,
            self.config,
            self.clock,
            self.calendar,
            c.ingestion,
            c.market_data,
            self.mode,
            c.notifications,
        )

    # -- schedule helpers ---------------------------------------------------------------

    def _at(self, d: date, hhmm: str) -> datetime:
        return self.schedule.at(d, hhmm)

    def _due(self, kind: str, slot: datetime, now: datetime) -> bool:
        return self.schedule.due(kind, slot, now)

    def _reconcile_due(self, now: datetime, d: date) -> bool:
        return self.schedule.reconcile_due(now, started=self._started)

    # -- one pass -----------------------------------------------------------------------

    def tick(self) -> list[dict[str, Any]]:
        """Run whatever is due now. Returns a summary of each job run."""
        self._refresh_config()
        if self._trading is None:
            reason = (
                "The worker is healthy and waiting for a paper connection in Setup. "
                "It will pick up saved credentials automatically; no restart is needed."
            )
            if not self._waiting_for_setup:
                with self.db.session() as s:
                    AuditRepository(s).record(
                        "system",
                        "worker.waiting_for_setup",
                        self.clock.now(),
                        "worker",
                        details={"reason": reason},
                    )
                log.info(reason)
                self._waiting_for_setup = True
            return [{"job": "none", "status": "waiting_for_setup", "reason": reason}]
        if self._waiting_for_setup:
            with self.db.session() as s:
                AuditRepository(s).record(
                    "system",
                    "worker.paper_connection_ready",
                    self.clock.now(),
                    "worker",
                    details={
                        "reason": "A paper adapter is configured. "
                        "Reconcile before permitting entries.",
                        "connection_version": self.trading.connection_fence.version,
                    },
                )
            self._waiting_for_setup = False
        if not self.leader.acquire():
            return [{"job": "none", "reason": "another worker holds the leader lock"}]
        if self.mode == "paper":
            self.trading.autopilot.sync()
        ran: list[dict[str, Any]] = []
        now = self.clock.now()
        d = self.calendar.local_date(now)
        slot = self.trading.slot(now)
        if self.mode == "paper" and self.recovery is not None and slot is not None:
            self.trading.watchlists.snapshot(d)
            if self._due("news", slot, now):
                ran.append(self._job("news", lambda: self._feed("news", slot)))
        if slot is not None and self._due("trading_cycle", slot, now):
            ran.append(self._job("trading_cycle", lambda: self._cycle(slot)))
        elif self._reconcile_due(now, d):
            ran.append(self._job("reconciliation", self._reconcile))
        self._started = True
        if self.calendar.is_session(d):
            if self.mode == "paper" and self.recovery is not None:
                week = d - timedelta(days=d.weekday())
                weekly_slot = self._at(self.calendar.next_session(week, inclusive=True), "09:00")
                for kind in ("earnings", "instruments"):
                    if now >= weekly_slot and self._due(kind, weekly_slot, now):
                        ran.append(self._job(kind, lambda kind=kind: self._feed(kind, weekly_slot)))
            ingest_at = self._at(d, self.config.schedule.daily_ingestion_time)
            if now >= ingest_at and self._due("ingestion", ingest_at, now):
                ran.append(self._job("ingestion", lambda: self._ingest(d, ingest_at)))
            if (
                any(x is not None for x in (self.regime, self.scanner, self.monitor))
                and now >= ingest_at
                and now >= self.calendar.session(d).close
                and self._ingested(ingest_at)
                and self._due("market_analysis", ingest_at, now)
            ):
                ran.append(self._job("market_analysis", lambda: self._analyse(ingest_at)))
            report_at = self._at(d, self.config.schedule.daily_report_time)
            if now >= report_at and self._due("daily_report", report_at, now):
                ran.append(self._job("daily_report", lambda: self._report(d, report_at)))
        if self.mode == "paper":
            ran.extend(self._catch_up(now, d))
        if self.mode == "paper" and self.config.ai.weekly_maintenance_enabled:
            data_day = self.calendar.last_completed_session(now)
            model_slot = self.schedule.maintenance_slot(data_day)
            if (
                now >= self.schedule.maintenance_ready(data_day)
                and self._ingested(self._at(data_day, self.config.schedule.daily_ingestion_time))
                and self._due("model_maintenance", model_slot, now)
            ):
                ran.append(
                    self._job("model_maintenance", lambda: self._maintain_models(model_slot))
                )
        if self.mode == "paper":
            self.trading.autopilot.sync()
        return ran

    def _job(self, name: str, fn) -> dict[str, Any]:
        if not self.leader.held:
            return {"job": name, "status": "skipped", "reason": "leader lock lost"}
        try:
            out = {"job": name, **fn()}
        except LockNotAcquiredError as exc:
            return {"job": name, "status": "skipped", "reason": str(exc)}
        except Exception as exc:
            log.exception("worker job failed", extra={"job": name})
            out = {
                "job": name,
                "status": "failed",
                "error": redact(f"{type(exc).__name__}: {exc}"),
            }
        if out.get("status") == "failed":
            kind = (
                EventKind.PROVIDER_FAILURE
                if name in ("ingestion", "news", "earnings", "instruments")
                else EventKind.JOB_FAILURE
            )
            follow_up = (
                "The scanner evaluation is complete; review its diagnostics and explicitly "
                "rerun after correcting its inputs."
                if out.get("scanner_status") == "failed"
                else f"It is retried in {int(RETRY_AFTER.total_seconds() // 60)} minutes."
            )
            safe_emit(
                self.events,
                kind,
                f"Worker job failed: {name}",
                f"The {name} job failed ({self.mode}). {follow_up}\n"
                f"Error: {out.get('error') or 'see the job record'}\n"
                f"Record: worker run {out.get('run_id', '-')}",
                details={k: v for k, v in out.items() if k != "job"},
                dedup_key=f"job-failed:{self.mode}:{name}",
            )
        return out

    def _cycle(self, slot: datetime) -> dict[str, Any]:
        result = self.trading.run_cycle(
            as_of=slot, triggered_by="worker", can_submit=lambda: self.leader.held
        )
        return {
            "status": result.status.value,
            "run_id": result.run_id,
            **{
                k: v
                for k, v in result.summary().items()
                if k in ("submitted", "rejected", "skipped")
            },
        }

    def _reconcile(self) -> dict[str, Any]:
        rec = self.trading.reconcile("worker")
        return {"status": rec.status, "reconciliation_id": rec.id}

    def _record(self, kind: str, slot: datetime, fn) -> dict[str, Any]:
        broker = self.trading.broker.name if isinstance(self.trading, TradingService) else None
        with self.db.session() as s:
            run_id = (
                WorkerRunRepository(s)
                .start(
                    mode=self.mode,
                    kind=kind,
                    slot=slot,
                    triggered_by="worker",
                    started_at=self.clock.now(),
                    config_sha256=self.config_sha256,
                    broker=broker,
                    paper_run_id=active_run_id(s, self.mode, broker),
                )
                .id
            )
        status, summary, error = "failed", {}, None
        try:
            status, summary = fn()
        except Exception as exc:
            error = redact(f"{type(exc).__name__}: {exc}")[:2000]
            log.exception("worker job failed", extra={"job": kind})
        with self.db.session() as s:
            row = WorkerRunRepository(s).get(run_id)
            assert row is not None
            row.status = status
            row.summary = summary
            row.error = error
            row.finished_at = self.clock.now()
        return {
            "status": status,
            "run_id": run_id,
            **({"error": error} if error else {}),
            **(
                {"scanner_status": summary["scanner_status"]} if "scanner_status" in summary else {}
            ),
        }

    def _ingest(self, d: date, slot: datetime) -> dict[str, Any]:
        symbols = (
            self.recovery.symbols()
            if self.mode == "paper" and self.recovery is not None
            else self.config.universe.all_symbols()
        )

        def work() -> tuple[str, dict[str, Any]]:
            result = self.ingestion.ingest_bars(
                symbols, timeframe=Timeframe.DAY_1, mode="incremental", triggered_by="worker"
            )
            status = {
                IngestionStatus.SUCCEEDED: "succeeded",
                IngestionStatus.PARTIAL: "partial",
            }.get(result.status, "failed")
            if status == "partial":
                safe_emit(
                    self.events,
                    EventKind.PROVIDER_FAILURE,
                    "Daily data ingestion was incomplete",
                    f"Daily bars for {d.isoformat()} were ingested only partly; signals for "
                    "the symbols without fresh data are refused by the freshness check.",
                    details=result.summary(),
                    dedup_key=f"ingestion-partial:{d.isoformat()}",
                )
            summary = result.summary()
            if self.mode == "paper" and self.recovery is not None:
                summary.update(self.recovery.repair(d))
                if summary["data_gaps"] and status == "succeeded":
                    status = "partial"
            return status, summary

        return self._record("ingestion", slot, work)

    def _feed(self, kind: str, slot: datetime) -> dict[str, Any]:
        assert self.recovery is not None
        return self._record(kind, slot, lambda: self.recovery.ingest(kind))

    def _catch_up(self, now: datetime, today: date) -> list[dict[str, Any]]:
        """Paper only: fetch the latest completed session's daily bars when they are missing.

        The regular schedule ingests at ``daily_ingestion_time`` on a session day.
        A fresh installation whose setup finishes on a weekend, a holiday or before
        the open (or a host that was down at that time) would otherwise wait until
        the *next* session's evening, and that session's entries would all be
        refused by the freshness check. This runs the missed slot now, then, before
        the next open, the market analysis that feeds the next session's watchlist.
        It never runs a slot that already completed and uses the normal retry pause.
        """
        data_day = self.calendar.last_completed_session(now)
        if data_day == today:
            return []  # today's own slot (above) handles it at the scheduled time
        slot = self._at(data_day, self.config.schedule.daily_ingestion_time)
        ran: list[dict[str, Any]] = []
        if (
            now >= slot
            and self._bars_configured()
            and self._due("ingestion", slot, now)
            and self._bars_behind(data_day)
        ):
            log.info(
                "catching up missed daily ingestion",
                extra={"session_date": data_day.isoformat()},
            )
            ran.append(self._job("ingestion", lambda: self._ingest(data_day, slot)))
        next_open = self.calendar.session(self.calendar.next_session(data_day)).open
        if (
            any(x is not None for x in (self.regime, self.scanner, self.monitor))
            and now < next_open
            and self._ingested(slot)
            and self._due("market_analysis", slot, now)
        ):
            ran.append(self._job("market_analysis", lambda: self._analyse(slot)))
        return ran

    def _bars_configured(self) -> bool:
        """A price-history provider exists; without one a catch-up could only fail."""
        registry = getattr(self.ingestion, "registry", None)
        if registry is None:
            return True
        try:
            registry.get(Capability.BARS)
        except CapabilityNotSupportedError:
            return False
        return True

    def _bars_behind(self, day: date) -> bool:
        """Whether any static-universe symbol lacks a stored daily bar for ``day``."""
        symbols = self.config.universe.all_symbols()
        cutoff = self.calendar.daily_bar_timestamp(day)
        with self.db.session() as s:
            latest = dict(
                s.execute(
                    select(Instrument.symbol, func.max(PriceBar.ts))
                    .join(PriceBar, PriceBar.instrument_id == Instrument.id)
                    .where(
                        Instrument.symbol.in_(symbols),
                        PriceBar.timeframe == Timeframe.DAY_1.value,
                        PriceBar.adjustment == self.config.data.bar_adjustment.value,
                    )
                    .group_by(Instrument.symbol)
                ).all()
            )
        return any(latest.get(symbol) is None or latest[symbol] < cutoff for symbol in symbols)

    def _ingested(self, slot: datetime) -> bool:
        """Daily ingestion for the slot finished (fully or partly): analysis may use it."""
        with self.db.session() as s:
            return WorkerRunRepository(s).done(self.mode, "ingestion", slot) is not None

    def _maintain_models(self, slot: datetime) -> dict[str, Any]:
        if self.ai is None:
            raise ConfigurationError("Model research is enabled but the AI service is unavailable.")
        maintenance = PaperModelMaintenance(
            self.ai,
            can_run=lambda: self.leader.held,
            progress=self._beat,
            events=self.events,
        )
        return self._record("model_maintenance", slot, lambda: maintenance.run(slot))

    def _analyse(self, slot: datetime) -> dict[str, Any]:
        """After ingestion: record the session's regime, then run the scanner.

        Both read completed daily bars only. A regime failure does not stop the
        scanner (which then records the unknown policy on its run)."""

        def work() -> tuple[str, dict[str, Any]]:
            summary: dict[str, Any] = {}
            status = "succeeded"
            if self.regime is not None:
                try:
                    row = self.regime.record(actor="worker")
                    summary["regime"] = row.get("regime")
                except Exception as exc:
                    log.exception("regime recording failed")
                    status = "partial"
                    summary["regime_error"] = redact(f"{type(exc).__name__}: {exc}")[:500]
            if self.scanner is not None:
                run = self.scanner.run(triggered_by="worker")
                summary["scanner_run_id"] = run["id"]
                summary["candidates"] = run["candidate_count"]
                summary["scanner_status"] = run["status"]
                if run["status"] == "failed":
                    status = "failed"
                elif run["status"] != "succeeded" and status != "failed":
                    status = "partial"
            if self.monitor is not None:
                try:
                    summary["model_monitoring"] = self.monitor.run()
                except Exception as exc:
                    log.exception("model monitoring failed")
                    if status != "failed":
                        status = "partial"
                    summary["monitoring_error"] = redact(f"{type(exc).__name__}: {exc}")[:500]
            if self.claude_trader is not None and self.claude_trader.enabled:
                # Never fails the job: any problem means HOLD for claude_trader next
                # session, recorded on its own audit row and reported as an event.
                summary["claude_trader"] = self.claude_trader.run(
                    as_of=self.clock.now(), actor="worker"
                )
            return status, summary

        return self._record("market_analysis", slot, work)

    def _report(self, d: date, slot: datetime) -> dict[str, Any]:
        def work() -> tuple[str, dict[str, Any]]:
            report = self.reporter.generate(d, triggered_by="worker")
            run = report.get("paper_run") or {}
            report_scope = (
                f"{self.mode}:{run['broker']}:{run['id']}"
                if self.mode == "paper" and run.get("broker") and run.get("id")
                else self.mode
            )
            safe_emit(
                self.events,
                EventKind.DAILY_SUMMARY,
                f"Daily summary {d.isoformat()} ({self.mode})",
                summary_text(report),
                details={"session_date": d.isoformat()},
                dedup_key=f"daily-summary:{report_scope}:{d.isoformat()}",
            )
            out: dict[str, Any] = {
                "session_date": d.isoformat(),
                "realized_pnl": report["trades"]["realized_pnl"],
            }
            # After the last session of a week or month, send that period's summary.
            nxt = self.reporter.calendar.next_session(d)
            for kind in ("weekly", "monthly"):
                _, period_end = period_bounds(kind, d)
                if nxt <= period_end:
                    continue
                try:
                    period = PeriodReporter(self.reporter).build(kind, d)
                except Exception as exc:
                    log.exception("period report failed", extra={"period": kind})
                    out[f"{kind}_error"] = redact(f"{type(exc).__name__}: {exc}")[:500]
                    continue
                safe_emit(
                    self.events,
                    EventKind.DAILY_SUMMARY,
                    f"{kind.capitalize()} summary {period['start_date']} to "
                    f"{period['end_date']} ({self.mode})",
                    period_summary_text(period),
                    details={"period": kind, "start_date": period["start_date"]},
                    dedup_key=f"{kind}-summary:{report_scope}:{period['start_date']}",
                )
                out[f"{kind}_summary"] = period["start_date"]
            return ("partial" if any(k.endswith("_error") for k in out) else "succeeded"), out

        return self._record("daily_report", slot, work)

    # -- the loop -----------------------------------------------------------------------

    def run(self, stop: threading.Event) -> None:
        log.info("worker started", extra={"mode": self.mode, "poll_seconds": self.poll_seconds})
        self.leader.start_heartbeat()
        try:
            while not stop.is_set():
                self._beat()
                failed = False
                try:
                    for job in self.tick():
                        if job.get("job") != "none":
                            log.info(
                                "worker job",
                                extra={
                                    "job_name": job.get("job"),
                                    **{
                                        k: v
                                        for k, v in job.items()
                                        if k in ("status", "run_id", "error")
                                    },
                                },
                            )
                except Exception:
                    failed = True
                    log.exception("worker pass failed")
                self._beat(finished_pass=True, failed=failed)
                if self.mode == "paper" and self.external_heartbeat is not None and not failed:
                    self.external_heartbeat.ping()
                stop.wait(self.poll_seconds)
        finally:
            if self.heartbeat is not None:
                self.heartbeat.stopped()
            try:
                if self.mode == "paper" and self.leader.held and self._trading is not None:
                    self.trading.autopilot.stopped()
            finally:
                self.leader.release()
            log.info("worker stopped")

    def _beat(self, finished_pass: bool = False, failed: bool = False) -> None:
        if self.heartbeat is not None:
            self.heartbeat.beat(finished_pass=finished_pass, failed=failed)
        if self.mode == "paper" and self.leader.held:
            broker = self._trading.broker if self._trading is not None else None
            http = getattr(broker, "http", None)
            breaker = getattr(http, "breaker", None)
            progress = (
                self.heartbeat.status()[1]
                if self.heartbeat is not None
                else {"max_stall_seconds": max(120, self.poll_seconds * 4)}
            )
            publish_worker_progress(
                self.leader.cache,
                mode=self.mode,
                broker=broker.name if broker is not None else None,
                now=self.clock.now(),
                lock_key=self.leader.key,
                lock_token=self.leader.token,
                progress=progress,
                circuit=breaker.state.value if breaker is not None else None,
                providers=self.ingestion.registry.status()
                if isinstance(self.ingestion, IngestionService)
                else None,
            )
