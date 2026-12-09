"""Operational events (fills, halts, failures) that services report for
notification. Services depend only on this protocol, never on a delivery
channel; reporting an event must never change what the service does, and a
sink must never raise into its caller."""

from __future__ import annotations

from enum import StrEnum
from typing import Any, Protocol


class EventKind(StrEnum):
    OPPORTUNITY = "opportunity"  # actionable signals in a trading cycle
    ORDER_EXECUTED = "order_executed"  # an entry or exit filled at the broker
    STOP_LOSS_HIT = "stop_loss_hit"
    TARGET_HIT = "target_hit"
    DAILY_SUMMARY = "daily_summary"
    RISK_BREACH = "risk_breach"  # an automatic halt was triggered
    EMERGENCY_SHUTDOWN = "emergency_shutdown"  # the kill switch was activated
    BROKER_FAILURE = "broker_failure"
    AUTOPILOT = "autopilot"
    PROVIDER_FAILURE = "provider_failure"
    RECONCILIATION = "reconciliation"  # discrepancies between journal and broker
    JOB_FAILURE = "job_failure"  # a worker job failed
    LIVE_GATE = "live_gate"  # live trading authorized or revoked
    ORDER_REJECTED = "order_rejected"  # the broker refused an approved order
    PARTIAL_FILL = "partial_fill"  # an order is partly filled
    MARKET_DATA_FAILURE = "market_data_failure"  # stale/missing data blocked a decision
    MODEL_DRIFT = "model_drift"  # a production model's inputs or calibration drifted
    SCANNER_COMPLETED = "scanner_completed"
    SCANNER_RANK_CHANGE = "scanner_rank_change"
    SCANNER_FAILURE = "scanner_failure"
    SCANNER_RISK_FAILURE = "scanner_risk_failure"
    TEST = "test"


class Severity(StrEnum):
    INFO = "info"
    WARNING = "warning"
    CRITICAL = "critical"

    @property
    def rank(self) -> int:
        return {"info": 0, "warning": 1, "critical": 2}[self.value]


DEFAULT_SEVERITY: dict[EventKind, Severity] = {
    EventKind.OPPORTUNITY: Severity.INFO,
    EventKind.ORDER_EXECUTED: Severity.INFO,
    EventKind.STOP_LOSS_HIT: Severity.WARNING,
    EventKind.TARGET_HIT: Severity.INFO,
    EventKind.DAILY_SUMMARY: Severity.INFO,
    EventKind.RISK_BREACH: Severity.CRITICAL,
    EventKind.EMERGENCY_SHUTDOWN: Severity.CRITICAL,
    EventKind.BROKER_FAILURE: Severity.CRITICAL,
    EventKind.AUTOPILOT: Severity.INFO,
    EventKind.PROVIDER_FAILURE: Severity.WARNING,
    EventKind.RECONCILIATION: Severity.WARNING,
    EventKind.JOB_FAILURE: Severity.WARNING,
    EventKind.LIVE_GATE: Severity.CRITICAL,
    EventKind.ORDER_REJECTED: Severity.WARNING,
    EventKind.PARTIAL_FILL: Severity.INFO,
    EventKind.MARKET_DATA_FAILURE: Severity.WARNING,
    EventKind.MODEL_DRIFT: Severity.WARNING,
    EventKind.SCANNER_COMPLETED: Severity.INFO,
    EventKind.SCANNER_RANK_CHANGE: Severity.INFO,
    EventKind.SCANNER_FAILURE: Severity.WARNING,
    EventKind.SCANNER_RISK_FAILURE: Severity.WARNING,
    EventKind.TEST: Severity.INFO,
}


class EventSink(Protocol):
    def emit(
        self,
        kind: EventKind,
        title: str,
        body: str,
        *,
        severity: Severity | None = None,
        details: dict[str, Any] | None = None,
        dedup_key: str | None = None,
        dedup_forever: bool = False,
    ) -> Any: ...


class NullSink:
    """Discards events (tests and processes without notifications)."""

    def emit(
        self,
        kind,
        title,
        body,
        *,
        severity=None,
        details=None,
        dedup_key=None,
        dedup_forever=False,
    ) -> None:
        return None


def safe_emit(sink: EventSink | None, kind: EventKind, title: str, body: str, **kw: Any) -> None:
    """Report an event; a failing sink is logged, never raised to the caller."""
    if sink is None:
        return
    try:
        sink.emit(kind, title, body, **kw)
    except Exception:  # pragma: no cover - the service already catches everything
        from backend.core.logging import get_logger

        get_logger(__name__).exception("event sink failed", extra={"kind": str(kind)})
