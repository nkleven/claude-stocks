"""Accelerated real-worker replay in an isolated, simulated paper account."""

from __future__ import annotations

import json
import math
from collections import Counter
from collections.abc import Callable, Iterator
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import select

from backend.brokerages.simulated import SimulatedBroker
from backend.container import AppContainer
from backend.core.cache import MemoryCache
from backend.core.calendar import get_calendar
from backend.core.clock import FixedClock
from backend.core.config import LoadedTradingConfig, Settings
from backend.core.enums import BrokerName, OrderSide, TradingMode
from backend.core.errors import ConfigurationError
from backend.core.jobs import JobManager
from backend.core.leader import LeaderLock
from backend.core.provenance import document_fingerprint, json_document
from backend.data.providers.registry import ProviderRegistry
from backend.database.models import Order, RiskDecisionRecord, SetupState, Trade, WorkerRun
from backend.database.repositories.system import AuditRepository
from backend.database.session import Database, run_migrations
from backend.execution.recovery import PaperDataRecovery
from backend.execution.replay_data import ReplayData
from backend.execution.runtime import PaperRuntime
from backend.execution.schedule import RETRY_AFTER, WorkerSchedule
from backend.execution.worker import TradingWorker

LIMITATIONS = [
    "Simulation only, never real paper-validation evidence or a profitability claim.",
    "Daily-close fills only; no intraday paths, liquidity, realistic queueing or partial fills.",
    "Stored adjusted history may contain revisions and survivorship bias; this is not a backtest.",
    "Tradability is assumed for active stored instruments, "
    "not verified historical account eligibility.",
    "News availability and earnings ingestion timestamps are used as stored; "
    "missing history is not reconstructed.",
    "No production model, credential-vault or account records are copied; "
    "external notification delivery is disabled.",
]


class WorkerReplay:
    def __init__(
        self,
        source: Database,
        trading: LoadedTradingConfig,
        settings: Settings,
        start: date,
        end: date,
        output: Path,
        *,
        source_config_sha256: str | None = None,
    ):
        if settings.trading_mode is not TradingMode.PAPER:
            raise ConfigurationError("Worker replay is paper-only; live mode is refused.")
        self.calendar = get_calendar()
        self.sessions = self.calendar.sessions(start, end) if start <= end else []
        if not self.sessions:
            raise ConfigurationError("Choose an ordered date range containing trading sessions.")
        self.start, self.end = start, end
        self.source_config_sha256 = source_config_sha256 or trading.sha256
        self.trading = trading.model_copy(
            update={"sha256": document_fingerprint(trading.config.model_dump(mode="json"))}
        )
        first = self.sessions[0]
        self.clock = FixedClock(self.calendar.session(self.calendar.previous_session(first)).close)
        self.provider = ReplayData(
            source, self.clock, self.calendar, trading.config.data.bar_adjustment, self.sessions[-1]
        )
        self.output = output.resolve()
        self.output.mkdir(parents=True, exist_ok=False)
        (self.output / "config.json").write_text(
            json.dumps(self.trading.config.model_dump(mode="json"), indent=2) + "\n"
        )
        self.db = Database(f"sqlite:///{self.output / 'replay.db'}")
        run_migrations(self.db.url)
        with self.db.session() as s:
            s.add(
                SetupState(
                    id=1,
                    version=1,
                    progress={},
                    completed_at=self.clock.now(),
                    updated_at=self.clock.now(),
                    updated_by="synthetic-replay",
                )
            )
            AuditRepository(s).record(
                "system",
                "replay.setup_initialized",
                self.clock.now(),
                "setup",
                1,
                {
                    "reason": "Explicit simulated setup in the isolated replay; "
                    "no real-account consent."
                },
            )
        self.cache = MemoryCache(monotonic=lambda: self.clock.now().timestamp())
        self.registry = ProviderRegistry({self.provider.name: self.provider}, {})
        self.settings = settings.model_copy(
            update={
                "broker": BrokerName.SIMULATED,
                "database_url": self.db.url,
                "redis_url": None,
                "smtp_host": None,
                "smtp_username": None,
                "smtp_password": None,
                "notify_email_to": [],
                "sec_edgar_user_agent": None,
                "heartbeat_url": None,
                "simulated_broker_state_path": self.output / "account.json",
            }
        )
        self.jobs: list[dict[str, Any]] = []
        self.violations: list[dict[str, Any]] = []
        self.checkpoints = 0
        self.c = self._container()
        self.runtime = PaperRuntime(self.c)
        self.worker = self._worker()
        self._audit(
            "replay.started",
            "Isolated historical worker simulation.",
            {
                "start": start,
                "end": end,
                "data_sha256": self.provider.sha256,
                "config_sha256": self.trading.sha256,
                "source_config_sha256": self.source_config_sha256,
                "limitations": LIMITATIONS,
            },
        )
        result = self.c.ingestion.ingest_bars(
            list(self.provider.bars), end=self.clock.now(), triggered_by="replay.bootstrap"
        )
        if result.status.value == "failed":
            self.close()
            raise ConfigurationError("Replay warm-up ingestion failed; inspect the replay records.")

    def _container(self) -> AppContainer:
        broker = SimulatedBroker(
            clock=self.clock,
            calendar=self.calendar,
            price_of=self.provider.price,
            starting_cash=self.settings.simulated_broker_starting_cash,
            state_path=self.output / "account.json",
        )
        c = AppContainer.build(
            self.settings,
            trading=self.trading,
            clock=self.clock,
            db=self.db,
            cache=self.cache,
            registry=self.registry,
            jobs=JobManager(self.cache, self.clock, inline=True),
            broker=broker,
            configure_logs=False,
        )
        if c.trader is None or not c.trader.broker.paper:
            raise ConfigurationError("Replay requires the simulated paper broker.")
        c.trader.sleep = lambda seconds: self.clock.advance(timedelta(seconds=seconds))
        self.trader = c.trader
        self._broker = broker
        return c

    @property
    def broker(self) -> SimulatedBroker:
        return self._broker

    def _worker(self) -> TradingWorker:
        return TradingWorker(
            db=self.db,
            trading_config=self.trading,
            clock=self.clock,
            calendar=self.calendar,
            trading=self.trader,
            ingestion=self.c.ingestion,
            reporter=self.c.reports,
            leader=LeaderLock(self.cache),
            events=self.c.notifications,
            regime=self.c.regime,
            scanner=self.c.scanner,
            monitor=self.c.monitor,
            ai=self.c.ai,
            reload_config=self.runtime.refresh,
            recovery=PaperDataRecovery(
                self.db,
                self.trading.config,
                self.clock,
                self.calendar,
                self.c.ingestion,
                self.c.market_data,
                "paper",
                self.c.notifications,
            ),
        )

    def _audit(self, action: str, reason: str, details: dict[str, Any]) -> None:
        with self.db.session() as s:
            AuditRepository(s).record(
                "system",
                action,
                self.clock.now(),
                details=json_document({"reason": reason, **details}),
            )

    def restart(self) -> None:
        self.worker.leader.release()
        self.c.close()
        self.c = self._container()
        self.runtime = PaperRuntime(self.c)
        self.worker = self._worker()
        self._audit(
            "replay.restarted", "Rebuild worker and broker from persistent simulation records.", {}
        )

    def timeline(self) -> Iterator[datetime]:
        cfg = self.trading.config
        day = self.start
        while day <= self.end:
            if self.calendar.is_session(day):
                session = self.calendar.session(day)
                begin = min(WorkerSchedule.at(day, "09:00"), session.open - timedelta(minutes=30))
                window, _ = WorkerSchedule(self.db, cfg, self.calendar, "paper").window(day)
                assert window is not None
                offset = int((window - begin).total_seconds() // 60)
                step = math.gcd(
                    cfg.schedule.signal_interval_minutes,
                    cfg.execution.reconcile_interval_minutes,
                    offset,
                    5,
                )
                finish = (
                    max(
                        session.close + timedelta(minutes=90),
                        WorkerSchedule.at(day, cfg.schedule.daily_ingestion_time),
                        WorkerSchedule.at(day, cfg.schedule.daily_report_time),
                    )
                    + RETRY_AFTER
                )
                times = {
                    begin + timedelta(minutes=n)
                    for n in range(0, int((finish - begin).total_seconds() // 60) + 1, step)
                }
                times.update(
                    (
                        WorkerSchedule.at(day, cfg.schedule.daily_ingestion_time),
                        WorkerSchedule.at(day, cfg.schedule.daily_report_time),
                    )
                )
                yield from sorted(times)
            else:
                yield WorkerSchedule.at(day, "12:00")
            day += timedelta(days=1)

    def step(self, at: datetime) -> list[dict[str, Any]]:
        if at < self.clock.now():
            raise ValueError("A replay clock cannot move backwards.")
        leader = self.worker.leader
        if leader.held and leader.cache is self.cache:
            # Virtual heartbeats cover accelerated time only for our healthy local cache.
            self.cache._extend(
                leader.key,
                leader.token,
                leader.ttl + (at - self.clock.now()).total_seconds(),
            )
        self.clock.set(at)
        self.broker.process()
        jobs = self.worker.tick()
        self.c, self.trader = self.runtime.current, self.worker.trading
        self.jobs.extend({"at": at.isoformat(), **job} for job in jobs)
        self.check_invariants()
        return jobs

    def check_invariants(self) -> None:
        # Inspect the local exchange oracle even when tests interrupt its API transport.
        positions = SimulatedBroker.get_positions(self.broker)
        orders = SimulatedBroker.list_orders(self.broker, status="open")
        stops = [
            leg
            for order in orders
            for leg in order.walk()
            if leg.side is OrderSide.SELL
            and leg.order_type in ("stop", "stop_limit")
            and not leg.is_final
            and leg.stop_price is not None
        ]
        for position in positions:
            protected = sum(
                stop.qty - stop.filled_qty for stop in stops if stop.symbol == position.symbol
            )
            if position.qty <= 0 or protected < position.qty:
                self.violations.append(
                    {
                        "at": self.clock.now().isoformat(),
                        "kind": "unprotected_position",
                        "symbol": position.symbol,
                        "qty": position.qty,
                        "protected": protected,
                    }
                )
        self.checkpoints += 1

    def run(
        self,
        before_tick: Callable[[WorkerReplay, datetime], None] | None = None,
    ) -> dict[str, Any]:
        for at in self.timeline():
            at = max(at, self.clock.now())
            if before_tick is not None:
                before_tick(self, at)
            self.step(at)
        final = self.trader.reconcile("replay.final")
        self.check_invariants()
        if final.status != "ok":
            self.violations.append({"kind": "unsettled_reconciliation", "status": final.status})
        with self.db.session() as s:
            orders = list(s.scalars(select(Order)))
            decisions = {d.id: d for d in s.scalars(select(RiskDecisionRecord))}
            parents = [o for o in orders if o.leg in ("entry", "exit") and o.broker_order_id]
            keys = [(o.signal_ref, o.leg) for o in parents if o.signal_ref]
            if len(keys) != len(set(keys)) or self.broker.submissions != len(parents):
                self.violations.append({"kind": "duplicate_or_unjournaled_order"})
            if any(
                not decisions.get(o.decision_id) or not decisions[o.decision_id].approved
                for o in parents
            ):
                self.violations.append({"kind": "order_without_risk_approval"})
            runs = list(s.scalars(select(WorkerRun).order_by(WorkerRun.id)))
            latest = {run.kind: run for run in runs}
            unresolved = [
                {"kind": run.kind, "error": run.error}
                for run in latest.values()
                if run.status in ("failed", "running")
            ]
            trades = list(s.scalars(select(Trade)))
            completed = {
                (run.kind, self.calendar.local_date(run.slot))
                for run in runs
                if run.status in ("succeeded", "partial")
            }
            missing_jobs = [
                {"kind": kind, "session_date": day.isoformat()}
                for day in self.sessions
                for kind in ("ingestion", "market_analysis", "daily_report")
                if (kind, day) not in completed
            ]
        report = {
            "status": "failed"
            if self.violations or unresolved or missing_jobs
            else "passed"
            if parents
            else "inconclusive",
            "category": "simulated",
            "start": self.start.isoformat(),
            "end": self.end.isoformat(),
            "sessions": len(self.sessions),
            "checkpoints": self.checkpoints,
            "data_sha256": self.provider.sha256,
            "config_sha256": self.trading.sha256,
            "source_config_sha256": self.source_config_sha256,
            "final_config_sha256": self.worker.config_sha256,
            "configuration_versions": self.runtime.settings.history(500),
            "data_coverage": {
                "bar_symbols": len(self.provider.bars),
                "news_articles": len(self.provider.news),
                "earnings_records": len(self.provider.earnings),
            },
            "jobs": dict(Counter(j["job"] for j in self.jobs)),
            "observed_failures": [j for j in self.jobs if j.get("status") == "failed"],
            "unresolved_failures": unresolved,
            "missing_jobs": missing_jobs,
            "violations": self.violations,
            "orders": len(parents),
            "closed_trades": sum(t.status == "closed" for t in trades),
            "final_reconciliation": final.status,
            "limitations": LIMITATIONS,
        }
        self._audit("replay.completed", f"Worker replay {report['status']}.", report)
        (self.output / "result.json").write_text(json.dumps(report, indent=2) + "\n")
        return report

    def close(self) -> None:
        self.worker.leader.release()
        self.c.close()

    def __enter__(self) -> WorkerReplay:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()
