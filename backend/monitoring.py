"""Metrics (Prometheus) and error reporting (Sentry, optional).

``/metrics`` is served only when ``METRICS_TOKEN`` is set and only to requests
that send it as a bearer token. Besides HTTP request counts and latencies it
reports, at scrape time and from the database, what an operator must see even
when the process that should report it is dead: the kill switch and halts,
account equity and drawdown, open trades and unsettled orders, the age of the
last reconciliation and of each worker job, and notification delivery failures.
A failing probe is counted in ``ats_scrape_errors_total``; it never fails the
scrape. Values are copied as recorded: nothing here is estimated.

Sentry is initialised only when ``SENTRY_DSN`` is set. Events are sent without
request bodies, cookies or user data (``send_default_pii=False``) and every
string in them is passed through the log redaction before it leaves.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from prometheus_client import CollectorRegistry, Counter, Histogram, generate_latest
from prometheus_client.core import GaugeMetricFamily
from sqlalchemy import func, select

from backend import __version__
from backend.core.logging import get_logger, redact

if TYPE_CHECKING:
    from backend.container import AppContainer
    from backend.core.config import Settings

log = get_logger(__name__)


class Metrics:
    """App-local counters and a read-only container snapshot per scrape."""

    def __init__(self):
        self.requests = Counter(
            "ats_http_requests",
            "HTTP requests by route template and status code.",
            ["method", "route", "status"],
            registry=None,
        )
        self.latency = Histogram(
            "ats_http_request_duration_seconds",
            "HTTP request latency by route template.",
            ["method", "route"],
            buckets=(0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10),
            registry=None,
        )
        self.scrape_errors = Counter(
            "ats_scrape_errors",
            "Metric probes that raised.",
            registry=None,
        )

    def render(self, container: AppContainer) -> bytes:
        registry = CollectorRegistry()
        for metric in (self.requests, self.latency):
            registry.register(metric)
        registry.register(TradingCollector(container, self.scrape_errors))
        registry.register(self.scrape_errors)
        return generate_latest(registry)

    def observe(self, method: str, route: str, status: int, seconds: float) -> None:
        self.requests.labels(method, route, str(status)).inc()
        self.latency.labels(method, route).observe(seconds)


def _gauge(name: str, doc: str, value: float | None, labels: dict[str, str] | None = None):
    g = GaugeMetricFamily(name, doc, labels=list(labels or {}))
    if value is not None:
        g.add_metric(list((labels or {}).values()), float(value))
    return g


class TradingCollector:
    def __init__(self, container: AppContainer, errors: Counter):
        self.c = container
        self.errors = errors

    def describe(self) -> list:
        return []  # collected lazily; nothing to describe up front

    def collect(self) -> Iterator[Any]:
        for probe in (
            self._system,
            self._risk,
            self._records,
            self._workers,
            self._notify,
            self._paper,
        ):
            try:
                yield from probe()
            except Exception:
                self.errors.inc()
                log.exception("metrics probe failed", extra={"probe": probe.__name__})

    def _paper(self):
        if self.c.settings.trading_mode.value != "paper":
            return
        from backend.execution.operator_metrics import paper_metrics

        yield from paper_metrics(
            self.c.db,
            self.c.cache,
            self.c.trading,
            self.c.clock,
            self.c.calendar,
            self.c.trader.broker.name if self.c.trader is not None else None,
            enabled=self.c.trader is not None,
        )

    def _system(self):
        c = self.c
        info = GaugeMetricFamily(
            "ats_build_info",
            "Version, mode and config hash.",
            labels=["version", "mode", "broker", "config_sha256"],
        )
        info.add_metric(
            [
                __version__,
                c.settings.trading_mode.value,
                c.settings.broker.value,
                c.trading.sha256[:12],
            ],
            1,
        )
        yield info
        yield _gauge("ats_database_up", "Database reachable (1) or not (0).", c.db.ping())
        yield _gauge("ats_cache_up", "Cache reachable (1) or not (0).", c.cache.ping())
        yield _gauge(
            "ats_live_trading_enabled",
            "LIVE_TRADING_ENABLED setting.",
            c.settings.live_trading_enabled,
        )

    def _risk(self):
        r = self.c.risk.status()
        yield _gauge("ats_kill_switch_active", "Kill switch on (1).", r["kill_switch"])
        yield _gauge("ats_trading_halted", "Automatic halt in force (1).", r["halted"])
        yield _gauge("ats_entries_allowed", "New entries allowed (1).", r["trading_allowed"])
        a = r.get("account") or {}
        if a:
            yield _gauge("ats_account_equity", "Last recorded account equity.", a.get("equity"))
            yield _gauge(
                "ats_account_drawdown_ratio", "Drawdown from peak (0..1).", a.get("drawdown_pct")
            )
            yield _gauge(
                "ats_account_daily_loss_ratio",
                "Loss vs the previous close (0..1).",
                a.get("daily_loss_pct"),
            )
            yield _gauge(
                "ats_account_snapshot_timestamp_seconds", "Time of that snapshot.", _ts(a.get("ts"))
            )

    def _records(self):
        o = self.c.records.overview()
        yield _gauge("ats_open_trades", "Open trades.", o["open_trades"])
        yield _gauge("ats_open_orders", "Open orders in the journal.", o["open_orders"])
        yield _gauge(
            "ats_unsettled_orders",
            "Orders pending submit or in unknown state.",
            o["unsettled_orders"],
        )
        rec = o.get("latest_reconciliation")
        if rec:
            yield _gauge(
                "ats_reconciliation_last_timestamp_seconds",
                "Start of the latest reconciliation.",
                _ts(rec["started_at"]),
            )
            yield _gauge(
                "ats_reconciliation_last_discrepancies",
                "Discrepancies found by the latest reconciliation.",
                rec["discrepancy_count"],
            )
            yield _gauge(
                "ats_reconciliation_last_failed",
                "Latest reconciliation failed (1).",
                rec["status"] == "failed",
            )

    def _workers(self):
        from backend.database.repositories.trading import WorkerRunRepository
        from backend.execution.schedule import JOB_KINDS

        g = GaugeMetricFamily(
            "ats_worker_last_run_timestamp_seconds",
            "Start of the latest run of each worker job, by its status.",
            labels=["kind", "status"],
        )
        with self.c.db.session() as s:
            repo = WorkerRunRepository(s)
            for kind in JOB_KINDS:
                run = repo.latest(self.c.settings.trading_mode.value, kind)
                if run is not None:
                    g.add_metric([kind, run.status], run.started_at.timestamp())
        yield g

    def _notify(self):
        from backend.database.models import Notification

        since = self.c.clock.now() - timedelta(hours=1)
        g = GaugeMetricFamily(
            "ats_notifications_last_hour",
            "Notifications in the last hour by status.",
            labels=["status"],
        )
        with self.c.db.session() as s:
            rows = s.execute(
                select(Notification.status, func.count(Notification.id))
                .where(Notification.created_at >= since)
                .group_by(Notification.status)
            ).all()
        counts = dict(rows)
        for st in ("sent", "failed", "suppressed", "skipped"):
            g.add_metric([st], counts.get(st, 0))
        yield g
        yield _gauge(
            "ats_notification_circuit_open",
            "E-mail delivery paused (1).",
            self.c.notifications.breaker.state.value != "closed",
        )


def _ts(value: Any) -> float | None:
    if value is None:
        return None
    if hasattr(value, "timestamp"):
        return value.timestamp()
    from datetime import datetime

    return datetime.fromisoformat(str(value)).timestamp()


# -- Sentry ------------------------------------------------------------------------------


def _scrub(value: Any) -> Any:
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, dict):
        return {k: _scrub(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_scrub(v) for v in value]
    return value


def before_send(event: dict[str, Any], _hint: dict[str, Any]) -> dict[str, Any]:
    """Redact every string and drop request data before an event leaves."""
    event = _scrub(event)
    request = event.get("request")
    if isinstance(request, dict):
        for key in ("data", "cookies", "headers", "query_string"):
            request.pop(key, None)
    event.pop("user", None)
    return event


def init_error_reporting(settings: Settings, component: str) -> bool:
    if settings.sentry_dsn is None:
        return False
    try:
        import sentry_sdk
    except ImportError:  # pragma: no cover - installed with the package
        log.error("SENTRY_DSN is set but sentry-sdk is not installed")
        return False
    sentry_sdk.init(
        dsn=settings.sentry_dsn.get_secret_value(),
        environment=settings.environment.value,
        release=f"ai-trading-system@{__version__}",
        send_default_pii=False,
        traces_sample_rate=settings.sentry_traces_sample_rate,
        before_send=before_send,
        server_name=component,
    )
    log.info("error reporting enabled", extra={"component": component})
    return True
