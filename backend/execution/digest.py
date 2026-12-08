"""Plain-language paper evidence. No network reads, order authority or DB writes."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from typing import Any

from sqlalchemy import select

from backend.core.calendar import NY, TradingCalendar
from backend.core.clock import Clock, ensure_utc
from backend.core.config import LoadedTradingConfig
from backend.core.provenance import json_document
from backend.database.models import (
    AccountSnapshot,
    Notification,
    Order,
    PaperRun,
    Reconciliation,
    RiskDecisionRecord,
    Trade,
    WorkerRun,
)
from backend.database.repositories.paper_runs import RunScope
from backend.database.session import Database
from backend.execution.operator_records import OperatorRecords
from backend.execution.overview import WORKING, OperatorOverview
from backend.execution.watchlist import PaperWatchlists


def _dollars(value: Any) -> str:
    return f"${value:,.2f}" if isinstance(value, int | float) else "not recorded"


class PaperDigest:
    def __init__(
        self,
        db: Database,
        trading: LoadedTradingConfig,
        clock: Clock,
        calendar: TradingCalendar,
        broker: str | None,
    ):
        self.db, self.trading, self.clock, self.calendar = db, trading, clock, calendar
        self.broker = broker

    def build(
        self,
        first: date,
        last: date,
        scope: RunScope,
        snapshots: list[AccountSnapshot],
        opened: list[Trade],
        closed: list[Trade],
    ) -> dict[str, Any]:
        now = self.clock.now()
        start = ensure_utc(datetime.combine(first, time(), tzinfo=NY))
        end = min(now, ensure_utc(datetime.combine(last + timedelta(days=1), time(), tzinfo=NY)))
        lines: list[str] = []
        result: dict[str, Any] = {
            "paper_run": scope.document(),
            "lines": lines,
            "decisions": [],
            "comparison": None,
            "open_risk": None,
            "watchlist": None,
            "events_scope": "Paper-mode operational events during this run's interval; "
            "notifications are not broker-attributed.",
        }
        if scope.id is None or scope.legacy or scope.broker is None:
            lines.append(
                "Legacy evidence has no attributable paper run. Detailed attribution, "
                "open risk and benchmark comparison are unavailable."
            )
            return result
        overview = OperatorOverview(
            self.db, self.trading, self.clock, self.calendar, "paper", scope.broker
        )
        with self.db.session() as s:
            run = s.get(PaperRun, scope.id)
            assert run is not None
            start = max(start, run.started_at)
            end = min(end, run.ended_at or end)
            opened = [trade for trade in opened if start <= trade.entry_at <= end]
            closed = [
                trade
                for trade in closed
                if trade.exit_at is not None and start <= trade.exit_at <= end
            ]
            points = [point for point in snapshots if start <= point.ts <= end]
            if points and points[0].equity > 0:
                curve, synthetic = overview.equity_curve(s, points)
                benchmark = curve[-1]["benchmark_equity"]
                comparison = {
                    "start": points[0].ts,
                    "end": points[-1].ts,
                    "account_return_pct": points[-1].equity / points[0].equity - 1,
                    "spy_return_pct": benchmark / points[0].equity - 1
                    if benchmark is not None
                    else None,
                    "synthetic_benchmark": synthetic,
                }
                result["comparison"] = comparison
                spy = comparison["spy_return_pct"]
                lines.append(
                    f"Observed snapshot interval {points[0].ts.isoformat()} to "
                    f"{points[-1].ts.isoformat()}: account "
                    f"{comparison['account_return_pct']:+.2%}; SPY "
                    + (f"{spy:+.2%}" if spy is not None else "not available")
                    + (" (synthetic benchmark)." if synthetic else ".")
                )
                rec = s.scalar(
                    select(Reconciliation)
                    .where(
                        Reconciliation.mode == "paper",
                        Reconciliation.broker == scope.broker,
                        Reconciliation.paper_run_id == scope.id,
                        Reconciliation.snapshot_id == points[-1].id,
                        Reconciliation.status == "ok",
                        Reconciliation.started_at <= end,
                    )
                    .order_by(Reconciliation.id.desc())
                    .limit(1)
                )
                orders = list(
                    s.scalars(
                        select(Order).where(
                            Order.mode == "paper",
                            Order.broker == scope.broker,
                            Order.paper_run_id == scope.id,
                            Order.created_at <= end,
                            Order.status.in_(WORKING),
                        )
                    )
                )
                references = {
                    row.id: row.reference_price
                    for row in s.scalars(
                        select(RiskDecisionRecord).where(
                            RiskDecisionRecord.id.in_([order.decision_id for order in orders])
                        )
                    )
                }
                risk, unknown = overview.open_risk(
                    rec.positions if rec else None, orders, references
                )
                budget = points[-1].equity * self.trading.config.risk.max_portfolio_risk_pct
                if run.ended_at is None and last >= self.calendar.local_date(now):
                    result["open_risk"] = {
                        "snapshot_at": points[-1].ts,
                        "orders_as_of": now,
                        "amount": risk,
                        "limit": budget,
                        "unknown": unknown,
                    }
                    lines.append(
                        f"Latest snapshot/current-order open risk: {_dollars(risk)} "
                        f"against {_dollars(budget)} current limit."
                        + (f" Unconfirmed protection: {', '.join(unknown)}." if unknown else "")
                        + " Stops do not guarantee a maximum loss."
                    )
                else:
                    lines.append(
                        "Historical open risk is unavailable: past working-order state "
                        "cannot be reconstructed from current orders."
                    )
            else:
                lines.append(
                    "No attributable account snapshots; SPY comparison and open risk "
                    "are unavailable, not zero."
                )
            events = list(
                s.scalars(
                    select(Notification)
                    .where(
                        Notification.mode == "paper",
                        Notification.created_at >= start,
                        Notification.created_at <= end,
                        Notification.severity.in_(("warning", "critical")),
                    )
                    .order_by(Notification.id.desc())
                    .limit(51)
                )
            )
            failures = list(
                s.scalars(
                    select(WorkerRun)
                    .where(
                        WorkerRun.mode == "paper",
                        WorkerRun.broker == scope.broker,
                        WorkerRun.paper_run_id == scope.id,
                        WorkerRun.started_at >= start,
                        WorkerRun.started_at <= end,
                        WorkerRun.status.in_(("failed", "partial")),
                    )
                    .order_by(WorkerRun.id.desc())
                    .limit(51)
                )
            )
            result["events"] = [
                {"id": row.id, "kind": row.kind, "title": row.title, "body": row.body}
                for row in events[:50]
            ]
            result["job_failures"] = [
                {"id": row.id, "kind": row.kind, "status": row.status, "error": row.error}
                for row in failures[:50]
            ]
            lines.extend(f"Operational alert: {row.title}. {row.body}" for row in events[:50])
            lines.extend(
                f"Job {row.kind} was {row.status}: {row.error or 'see System health'}."
                for row in failures[:50]
            )
            if len(events) > 50 or len(failures) > 50:
                lines.append(
                    "Showing the latest 50 alerts/jobs. See Activity and System health "
                    "for the remaining recorded events."
                )
            records = OperatorRecords(
                self.db, self.trading, self.clock, self.calendar, "paper", scope.broker
            )
            chains = {}
            for trade in {trade.id: trade for trade in [*opened, *closed]}.values():
                chain = records.decision_chain(trade.id, scope.id, session=s)
                if chain is not None:
                    signal = chain.get("signal")
                    scanner = chain.get("scanner")
                    compact = {
                        "trade": chain["trade"],
                        "signal": {key: signal[key] for key in ("id", "strategy", "reason")}
                        if signal
                        else None,
                        "scanner": {key: scanner[key] for key in ("id", "run_id", "rank", "score")}
                        if scanner
                        else None,
                        "risk_decisions": [
                            {
                                key: row[key]
                                for key in (
                                    "id",
                                    "intent",
                                    "approved",
                                    "approved_qty",
                                    "reference_price",
                                    "stop",
                                    "target",
                                )
                            }
                            for row in chain["risk_decisions"]
                        ],
                    }
                    chains[trade.id] = compact
                    result["decisions"].append(compact)
            for trade in opened:
                chain = chains.get(trade.id) or {}
                signal = chain.get("signal") or {}
                scanner = chain.get("scanner")
                entry = next(
                    (
                        row
                        for row in chain.get("risk_decisions", [])
                        if row["intent"] == "open" and row["approved"]
                    ),
                    None,
                )
                lines.append(
                    f"Opened {trade.symbol} x{trade.qty} at {_dollars(trade.entry_price)}: "
                    f"{(trade.strategy or 'unattributed').replace('_', ' ')}; "
                    f"{signal.get('reason') or 'signal explanation not recorded'}. "
                    + (
                        f"Scanner rank #{scanner['rank']}, score {scanner['score']:.1f}. "
                        if scanner
                        else "No scanner candidate linked (static or missing evidence). "
                    )
                    + (
                        f"Risk decision #{entry['id']} approved {entry['approved_qty']} shares; "
                        f"stop {_dollars(entry['stop'])}, target {_dollars(entry['target'])}."
                        if entry
                        else "Sealed risk-decision link is not available in this record."
                    )
                )
            for trade in closed:
                lines.append(
                    f"Closed {trade.symbol} x{trade.qty} at {_dollars(trade.exit_price)}: "
                    f"{(trade.exit_reason or 'reason not recorded').replace('_', ' ')}. "
                    f"Recorded fill P&L {_dollars(trade.realized_pnl)}."
                )
            if not opened and not closed:
                lines.append(
                    "No entries or exits were recorded in this period. Rejected decisions "
                    "and job status above explain recorded restrictions; inactivity "
                    "alone does not prove a system failure."
                )
            if run.ended_at is None and last >= self.calendar.local_date(now):
                next_day = self.calendar.next_session(self.calendar.local_date(now))
                preview = PaperWatchlists(
                    self.db, self.trading, self.clock, self.calendar, "paper"
                ).preview(next_day, session=s)
                result["watchlist"] = preview
                lines.append(
                    f"Next session {next_day}: "
                    + ", ".join(item["symbol"] for item in preview["entries"])
                    + f". {preview['details']['reason']} "
                    + (
                        "Already frozen."
                        if preview["frozen"]
                        else "Provisional only; the session snapshot freezes at the next session."
                    )
                )
            else:
                lines.append(
                    "Historical/archived report: no current next-session watchlist "
                    "is attributed to this run."
                )
        return json_document(result)
