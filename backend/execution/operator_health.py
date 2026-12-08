"""Paper-worker progress publication and stored operator diagnostics."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import func, select

from backend.core.cache import Cache
from backend.core.calendar import TradingCalendar
from backend.core.clock import Clock
from backend.core.config import LoadedTradingConfig
from backend.core.enums import Timeframe
from backend.core.logging import get_logger
from backend.core.provenance import document_fingerprint, json_document
from backend.database.models import (
    Instrument,
    PaperRun,
    PriceBar,
    Reconciliation,
    SessionWatchlist,
    WorkerRun,
)
from backend.database.session import Database

log = get_logger(__name__)


def _key(broker: str | None) -> str:
    return f"operator:worker:paper:{broker or 'none'}"


def publish_worker_progress(
    cache: Cache,
    *,
    mode: str,
    broker: str | None,
    now: datetime,
    lock_key: str,
    lock_token: str,
    progress: dict[str, Any],
    circuit: str | None,
    providers: list[dict[str, Any]] | None = None,
) -> None:
    if mode != "paper":
        raise ValueError("Paper-worker progress publication refuses live mode.")
    cache.set_json(
        _key(broker),
        {
            "at": now.isoformat(),
            "lock_key": lock_key,
            "lease_fingerprint": document_fingerprint(lock_token),
            "progress": progress,
            "broker_circuit": circuit,
            "providers": providers,
        },
        ttl_seconds=max(120, float(progress["max_stall_seconds"]) * 2),
    )


class OperatorHealth:
    def __init__(
        self,
        db: Database,
        cache: Cache,
        trading: LoadedTradingConfig,
        clock: Clock,
        calendar: TradingCalendar,
        mode: str,
        broker: str | None,
    ):
        self.db, self.cache, self.trading = db, cache, trading
        self.clock, self.calendar, self.mode, self.broker = clock, calendar, mode, broker

    def build(self) -> dict[str, Any]:
        now = self.clock.now()
        report = self.cache.get_json(_key(self.broker)) if self.mode == "paper" else None
        worker: dict[str, Any] = {
            "status": "unknown",
            "at": None,
            "seconds_since_progress": None,
            "leader_lock": "unknown",
            "broker_circuit": None,
            "providers": None,
            "cache_backend": self.cache.backend,
            "note": "No shared worker progress is available. Memory cache cannot report "
            "another process; production needs shared Redis. Unknown is not healthy.",
        }
        if report is not None:
            try:
                at = datetime.fromisoformat(report["at"])
                progress = report["progress"]
                if not isinstance(progress, dict):
                    raise ValueError("Invalid worker progress.")
                age = (now - at).total_seconds()
                lock_key = report["lock_key"]
                if not isinstance(lock_key, str) or not lock_key.startswith("lock:"):
                    raise ValueError("Invalid worker lock reference.")
                raw_lease = self.cache.get(lock_key)
                held = (
                    raw_lease is not None
                    and document_fingerprint(raw_lease) == report["lease_fingerprint"]
                )
                healthy = (
                    0 <= age <= float(progress["max_stall_seconds"])
                    and not progress.get("stopped", False)
                    and held
                )
                worker.update(
                    status="ok" if healthy else "stale",
                    at=at,
                    seconds_since_progress=age,
                    leader_lock="held" if held else "not held by this report",
                    broker_circuit=report.get("broker_circuit"),
                    providers=report.get("providers"),
                    note="Latest leader progress; the lease is checked separately. "
                    "This does not prove that the broker or data provider is reachable.",
                )
            except (KeyError, TypeError, ValueError):
                log.warning("invalid shared worker progress; health is unknown")
        with self.db.session() as s:
            run = (
                s.scalar(
                    select(PaperRun).where(
                        PaperRun.broker == self.broker, PaperRun.ended_at.is_(None)
                    )
                )
                if self.mode == "paper"
                else None
            )
            recs = (
                list(
                    s.scalars(
                        select(Reconciliation)
                        .where(
                            Reconciliation.mode == "paper",
                            Reconciliation.broker == self.broker,
                            Reconciliation.paper_run_id == run.id,
                            Reconciliation.started_at <= now,
                        )
                        .order_by(Reconciliation.id.desc())
                        .limit(100)
                    )
                )
                if run
                else []
            )
            failures = (
                list(
                    s.scalars(
                        select(WorkerRun)
                        .where(
                            WorkerRun.mode == "paper",
                            WorkerRun.broker == self.broker,
                            WorkerRun.paper_run_id == run.id,
                            WorkerRun.status.in_(("failed", "partial")),
                            WorkerRun.started_at <= now,
                        )
                        .order_by(WorkerRun.id.desc())
                        .limit(20)
                    )
                )
                if run
                else []
            )
            daily = dict(
                s.execute(
                    select(Instrument.symbol, func.max(PriceBar.ts))
                    .join(PriceBar)
                    .where(
                        PriceBar.timeframe == Timeframe.DAY_1.value,
                        PriceBar.available_at <= now,
                        PriceBar.adjustment == self.trading.config.data.bar_adjustment.value,
                    )
                    .group_by(Instrument.symbol)
                ).all()
            )
            symbols = set(self.trading.config.universe.symbols)
            watchlist = s.scalar(
                select(SessionWatchlist).where(
                    SessionWatchlist.session_date == self.calendar.local_date(now)
                )
            )
            if watchlist:
                symbols.update(entry["symbol"] for entry in watchlist.entries)
            expected = self.calendar.last_completed_session(now)
            freshness = [
                {
                    "symbol": symbol,
                    "latest_bar": daily.get(symbol),
                    "expected_session": expected,
                    "status": "fresh"
                    if symbol in daily and self.calendar.local_date(daily[symbol]) >= expected
                    else "stale"
                    if symbol in daily
                    else "missing",
                }
                for symbol in sorted(symbols)
            ]
            return json_document(
                {
                    "mode": self.mode,
                    "worker": worker,
                    "paper_run_id": run.id if run else None,
                    "reconciliation": {
                        "clean_rate": sum(row.status == "ok" for row in recs) / len(recs)
                        if recs
                        else None,
                        "sample": len(recs),
                        "latest_status": recs[0].status if recs else None,
                        "latest_at": recs[0].finished_at if recs else None,
                        "latest_error": recs[0].error if recs else None,
                        "discrepancies": recs[0].discrepancies if recs else [],
                    },
                    "freshness": freshness,
                    "job_failures": [
                        {
                            "id": row.id,
                            "kind": row.kind,
                            "status": row.status,
                            "at": row.started_at,
                            "error": row.error,
                        }
                        for row in failures
                    ],
                }
            )
