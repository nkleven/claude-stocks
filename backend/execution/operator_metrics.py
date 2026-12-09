"""Stored-only paper operations metrics; never broker probes or control mutations."""

from __future__ import annotations

from datetime import datetime, timedelta

from prometheus_client.core import GaugeMetricFamily
from sqlalchemy import func, select

from backend.core.cache import Cache
from backend.core.calendar import TradingCalendar
from backend.core.clock import Clock
from backend.core.config import LoadedTradingConfig
from backend.core.enums import OrderStatus
from backend.database.models import AutopilotState, Order, PaperRun, SetupState, WorkerRun
from backend.database.session import Database
from backend.execution.autopilot import AutopilotService
from backend.execution.operator_health import OperatorHealth
from backend.execution.schedule import JOB_KINDS


def gauge(name: str, description: str, value: float) -> GaugeMetricFamily:
    metric = GaugeMetricFamily(name, description)
    metric.add_metric([], value)
    return metric


def paper_metrics(
    db: Database,
    cache: Cache,
    trading: LoadedTradingConfig,
    clock: Clock,
    calendar: TradingCalendar,
    broker: str | None,
    *,
    enabled: bool,
):
    status = AutopilotService(db, trading, clock, calendar, "paper", enabled=enabled).status()
    health = OperatorHealth(db, cache, trading, clock, calendar, "paper", broker).build()
    states = GaugeMetricFamily(
        "ats_autopilot_state", "Effective paper state (one-hot).", labels=["state"]
    )
    for state in ("running", "paused", "halted", "stopped"):
        states.add_metric([state], int(status["state"] == state))
    yield states
    yield gauge(
        "ats_autopilot_entries_allowed",
        "Paper entry policy permits entries (not an approval).",
        int(status["entries_allowed"]),
    )
    worker = health["worker"]
    yield gauge(
        "ats_worker_heartbeat_healthy",
        "Fresh progress from the exact current lease holder.",
        int(worker["status"] == "ok"),
    )
    yield gauge(
        "ats_worker_leader_held",
        "The published worker report still owns its exact lease.",
        int(worker["leader_lock"] == "held"),
    )
    if worker["at"] is not None:
        yield gauge(
            "ats_worker_progress_timestamp_seconds",
            "Recorded leader progress timestamp.",
            datetime.fromisoformat(worker["at"]).timestamp(),
        )
    if worker["status"] == "ok" and worker["broker_circuit"] is not None:
        yield gauge(
            "ats_broker_circuit_open",
            "Worker broker circuit is open or half-open.",
            int(worker["broker_circuit"] != "closed"),
        )
    if health["reconciliation"]["clean_rate"] is not None:
        yield gauge(
            "ats_reconciliation_clean_ratio",
            "Clean fraction of up to 100 current-run checks.",
            health["reconciliation"]["clean_rate"],
        )
    freshness = GaugeMetricFamily(
        "ats_data_freshness",
        "Available daily bar freshness vs the last completed NYSE session.",
        labels=["symbol", "status"],
    )
    bar_time = GaugeMetricFamily(
        "ats_data_last_bar_timestamp_seconds", "Latest available daily bar.", labels=["symbol"]
    )
    for row in health["freshness"]:
        for state in ("fresh", "stale", "missing"):
            freshness.add_metric([row["symbol"], state], int(row["status"] == state))
        if row["latest_bar"] is not None:
            bar_time.add_metric(
                [row["symbol"]], datetime.fromisoformat(row["latest_bar"]).timestamp()
            )
    yield freshness
    yield bar_time
    with db.session() as s:
        setup = s.get(SetupState, 1)
        yield gauge(
            "ats_worker_expected",
            "Connected paper worker or completed setup expects a leader.",
            int(enabled or (setup is not None and setup.completed_at is not None)),
        )
        autopilot = s.get(AutopilotState, 1)
        yield gauge(
            "ats_broker_entries_suspended",
            "Stored broker recovery pause (not a health probe).",
            int(autopilot is not None and autopilot.broker_paused),
        )
        run = s.scalar(
            select(PaperRun).where(
                PaperRun.broker == broker,
                PaperRun.ended_at.is_(None),
            )
        )
        run_id = run.id if run else None
        scope = (
            run is not None,
            WorkerRun.mode == "paper",
            WorkerRun.broker == broker,
            WorkerRun.paper_run_id == run_id,
        )
        failures = dict(
            s.execute(
                select(WorkerRun.kind, func.count())
                .where(
                    *scope,
                    WorkerRun.started_at >= clock.now() - timedelta(hours=1),
                    WorkerRun.started_at <= clock.now(),
                    WorkerRun.status.in_(("failed", "partial")),
                )
                .group_by(WorkerRun.kind)
            ).all()
        )
        jobs = GaugeMetricFamily(
            "ats_worker_job_failures_last_hour",
            "Current-run failed/partial job attempts in the last hour.",
            labels=["kind"],
        )
        for kind in JOB_KINDS:
            jobs.add_metric([kind], failures.get(kind, 0))
        yield jobs
        cycle = s.scalar(
            select(WorkerRun)
            .where(
                *scope,
                WorkerRun.kind == "trading_cycle",
                WorkerRun.finished_at.is_not(None),
                WorkerRun.finished_at <= clock.now(),
            )
            .order_by(WorkerRun.finished_at.desc(), WorkerRun.id.desc())
            .limit(1)
        )
        if cycle is not None and cycle.finished_at >= cycle.started_at:
            yield gauge(
                "ats_cycle_last_duration_seconds",
                "Latest completed current-run cycle duration.",
                (cycle.finished_at - cycle.started_at).total_seconds(),
            )
        counts = dict(
            s.execute(
                select(Order.status, func.count())
                .where(
                    run is not None,
                    Order.mode == "paper",
                    Order.broker == broker,
                    Order.paper_run_id == run_id,
                )
                .group_by(Order.status)
            ).all()
        )
        outcomes = GaugeMetricFamily(
            "ats_order_outcomes",
            "Current paper-run orders by current normalized state (not a counter).",
            labels=["broker", "paper_run_id", "status"],
        )
        for state in OrderStatus:
            outcomes.add_metric(
                [broker or "none", str(run_id or "none"), state.value], counts.get(state.value, 0)
            )
        yield outcomes
