"""Advisory research only: no broker, order gateway or risk-control dependencies."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from backend.ai.service import AIService
from backend.core.enums import TradingMode
from backend.core.errors import LockNotAcquiredError, ModelArtifactError, ModelRegistryError
from backend.core.events import EventKind, EventSink, safe_emit
from backend.core.logging import redact
from backend.database.repositories.market import BarRepository, InstrumentRepository
from backend.database.repositories.system import AuditRepository


class PaperModelMaintenance:
    def __init__(
        self,
        ai: AIService,
        *,
        can_run: Callable[[], bool],
        progress: Callable[[], None],
        events: EventSink | None = None,
    ):
        self.ai, self.can_run, self.progress, self.events = ai, can_run, progress, events

    def _checkpoint(self) -> None:
        if not self.can_run():
            raise LockNotAcquiredError("Paper model maintenance stopped: worker leadership lost.")
        self.progress()

    def run(self, slot: datetime) -> tuple[str, dict[str, Any]]:
        ai = self.ai
        if ai.mode is not TradingMode.PAPER or not ai.ai.weekly_maintenance_enabled:
            raise ModelRegistryError("Weekly model maintenance is opt-in and paper-only.")
        self._checkpoint()
        now = ai.clock.now()
        end = ai.calendar.last_completed_session(now)
        sessions = ai.calendar.sessions(
            end - timedelta(days=ai.ai.maintenance_lookback_sessions * 2),
            end,
        )[-ai.ai.maintenance_lookback_sessions :]
        expected_bar = ai.calendar.daily_bar_timestamp(end)
        symbols, excluded = [], []
        with ai.db.session() as s:
            instruments, bars = InstrumentRepository(s), BarRepository(s)
            for symbol in ai.config.universe.symbols:
                instrument = instruments.get(symbol)
                latest = (
                    bars.get(
                        instrument.id,
                        ai.config.data.default_timeframe,
                        ai.config.data.bar_adjustment,
                        as_of=now,
                        limit=1,
                    )
                    if instrument
                    else []
                )
                if latest and latest[-1].ts == expected_bar:
                    symbols.append(symbol)
                else:
                    excluded.append(symbol)
        summary: dict[str, Any] = {
            "reason": "Weekly opt-in paper research on fresh, stored, point-in-time bars.",
            "slot": slot.isoformat(),
            "as_of": now.isoformat(),
            "excluded_stale_or_missing_symbols": excluded,
            "models": [],
        }
        try:
            if not symbols:
                raise ValueError(
                    "No symbols have the last completed session's available daily bar."
                )
            plans = ai.plan_suite(start=sessions[0], end=end, symbols=symbols)
        except ValueError as exc:
            summary["error"] = str(exc)
            self._finish(summary)
            return "partial", summary
        failures = 0
        for plan in plans:
            self._checkpoint()
            row: dict[str, Any] = {"name": plan.spec.name}
            try:
                model = ai.train(plan, "system").model
                row.update(
                    model_id=model["id"],
                    status="challenger",
                    synthetic_data=model["synthetic_data"],
                )
                with ai.db.session() as s:
                    AuditRepository(s).record(
                        "system",
                        "ai.paper_challenger_registered",
                        ai.clock.now(),
                        "ml_model",
                        model["id"],
                        {"reason": summary["reason"], "slot": slot.isoformat()},
                    )
                self._checkpoint()
                comparison = ai.compare(model["id"], "system")
                row["comparison_id"] = comparison["id"]
                if ai.ai.auto_promote_in_paper:
                    self._checkpoint()
                    try:
                        ai.promote_paper_challenger(model["id"])
                        row["status"] = "promoted"
                    except (ModelRegistryError, ModelArtifactError) as exc:
                        row["promotion_refused"] = str(exc)
            except (ValueError, ModelRegistryError, ModelArtifactError) as exc:
                failures += 1
                row["error"] = redact(f"{type(exc).__name__}: {exc}")
            summary["models"].append(row)
        self._checkpoint()
        self._finish(summary)
        return "partial" if failures else "succeeded", summary

    def _finish(self, summary: dict[str, Any]) -> None:
        with self.ai.db.session() as s:
            AuditRepository(s).record(
                "system",
                "ai.paper_maintenance_completed",
                self.ai.clock.now(),
                details=summary,
            )
        models = summary["models"]
        promoted = sum(row.get("status") == "promoted" for row in models)
        errors = sum("error" in row for row in models) + int("error" in summary)
        safe_emit(
            self.events,
            EventKind.JOB_FAILURE if errors else EventKind.AUTOPILOT,
            "Paper model research completed"
            if not errors
            else "Paper model research needs attention",
            f"Reviewed {len(models)} suite models; promoted {promoted}; failures {errors}. "
            "Challengers are advisory only. Review AI analysis and the audit log for reasons.",
            details=summary,
            dedup_key=f"paper-model-maintenance:{summary['slot']}",
        )
