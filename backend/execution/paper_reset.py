"""Explicit, resumable paper-account reset through the sealed execution gateway."""

from __future__ import annotations

import time
from datetime import datetime
from typing import TYPE_CHECKING, Any
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from backend.core.enums import OrderIntent, OrderLeg, OrderSide
from backend.core.errors import BrokerError, LockNotAcquiredError, RiskControlStateError
from backend.core.events import EventKind, Severity, safe_emit
from backend.core.logging import get_logger, redact
from backend.database.models import Order, PaperResetRequest, RiskDecisionRecord, Trade
from backend.database.repositories.paper_runs import active_run_id, pending_reset, rollover
from backend.database.repositories.system import AuditRepository
from backend.database.repositories.trading import OrderRepository, TradeRepository
from backend.execution.journal import OrderContext
from backend.execution.service import CYCLE_LOCK, CYCLE_LOCK_TTL, TradingService, order_key
from backend.risk.models import OrderProposal

if TYPE_CHECKING:
    from backend.execution.reconcile import ReconcileResult
    from backend.execution.reports import DailyReporter

log = get_logger(__name__)
CONFIRMATION = "RESET PAPER ACCOUNT"


def request_dict(row: PaperResetRequest) -> dict[str, Any]:
    return {
        "id": row.id,
        "broker": row.broker,
        "expected_run_id": row.expected_run_id,
        "label": row.label,
        "actor": row.actor,
        "reason": row.reason,
        "status": row.status,
        "stage": row.stage,
        "new_run_id": row.new_run_id,
        "error": row.error,
        "created_at": row.created_at.isoformat(),
        "updated_at": row.updated_at.isoformat(),
    }


class PaperAccountReset:
    def __init__(self, trader: TradingService, reports: DailyReporter):
        self.trader, self.reports = trader, reports
        self.db, self.clock, self.broker = trader.db, trader.clock, trader.broker
        self.deadline: float | None = None

    def require_paper(self) -> None:
        t = self.trader
        t._guard_connection()
        if self.deadline is not None and time.monotonic() >= self.deadline:
            raise RiskControlStateError(
                "The paper reset reached its three-minute work limit. Entries stay paused; "
                "retry the same request after reconciliation."
            )
        if (
            t.mode != "paper"
            or not self.broker.paper
            or t.live_gate.settings.trading_mode.value != "paper"
        ):
            raise RiskControlStateError("Account reset is available only for a paper broker.")
        if t.risk.controls().kill_switch:
            raise RiskControlStateError(
                "The kill switch is on. A paper reset cannot bypass it; an administrator "
                "must review it separately."
            )

    def _request(
        self,
        operation_id: str,
        expected_run_id: int,
        label: str,
        actor: str,
        reason: str,
    ) -> dict[str, Any]:
        with self.trader._operation():
            return self._request_locked(operation_id, expected_run_id, label, actor, reason)

    def _request_locked(
        self,
        operation_id: str,
        expected_run_id: int,
        label: str,
        actor: str,
        reason: str,
    ) -> dict[str, Any]:
        now = self.clock.now()
        try:
            with self.db.session() as s:
                row = s.get(PaperResetRequest, operation_id)
                if row is not None:
                    if (row.broker, row.expected_run_id, row.label, row.reason) != (
                        self.broker.name,
                        expected_run_id,
                        label,
                        reason,
                    ):
                        raise ValueError("This reset ID already belongs to a different request.")
                    return request_dict(row)
                if pending_reset(s, self.broker.name) is not None:
                    raise LockNotAcquiredError(
                        "Finish the pending paper reset before starting another."
                    )
                if (active_run_id(s, "paper", self.broker.name) or 0) != expected_run_id:
                    raise LockNotAcquiredError(
                        "The paper run changed. Refresh Settings before resetting."
                    )
                row = PaperResetRequest(
                    id=operation_id,
                    broker=self.broker.name,
                    expected_run_id=expected_run_id,
                    label=label,
                    actor=actor,
                    reason=reason,
                    status="pending",
                    stage="closing",
                    created_at=now,
                    updated_at=now,
                )
                s.add(row)
                s.flush()
                AuditRepository(s).record(
                    actor,
                    "paper_reset.requested",
                    now,
                    "paper_reset",
                    operation_id,
                    {
                        "reason": reason,
                        "broker": self.broker.name,
                        "expected_run_id": expected_run_id,
                    },
                )
                return request_dict(row)
        except IntegrityError:
            raise LockNotAcquiredError(
                "Another paper reset is pending. Refresh Settings."
            ) from None

    def run(
        self,
        *,
        operation_id: str,
        expected_run_id: int,
        label: str,
        actor: str,
        reason: str,
        confirmation: str,
    ) -> dict[str, Any]:
        self.require_paper()
        if confirmation != CONFIRMATION:
            raise ValueError(
                f'Type "{CONFIRMATION}" exactly to cancel orders and flatten paper positions.'
            )
        operation_id = str(UUID(operation_id))
        label, reason = redact(label.strip()), redact(reason.strip())
        if (
            actor == "system"
            or not actor.strip()
            or not 1 <= len(label) <= 80
            or not 3 <= len(reason) <= 500
        ):
            raise ValueError(
                "A human administrator, a label, and a reason of 3-500 characters are required."
            )
        request = self._request(operation_id, expected_run_id, label, actor, reason)
        if request["status"] == "completed":
            return request
        try:
            self.trader.autopilot.change("paused", actor, f"Paper reset requested: {reason}"[:500])
            with self.trader.cache.lock(CYCLE_LOCK, ttl_seconds=CYCLE_LOCK_TTL):
                self.deadline = time.monotonic() + 180
                self.require_paper()
                with self.db.session() as s:
                    row = s.get(PaperResetRequest, operation_id)
                    assert row is not None
                    stage, new_run_id, created = row.stage, row.new_run_id, row.created_at
                    row.status, row.error, row.updated_at = "pending", None, self.clock.now()
                    AuditRepository(s).record(
                        actor,
                        "paper_reset.executing",
                        self.clock.now(),
                        "paper_reset",
                        operation_id,
                        {"reason": reason, "stage": stage},
                    )
                if stage == "closing":
                    rec = self._flatten(operation_id, created, actor, reason)
                    self._flat(rec)
                    self.reports.generate(self.trader.calendar.local_date(self.clock.now()), actor)
                    assert rec.snapshot is not None
                    with self.db.session() as s:
                        new = rollover(
                            s,
                            broker=self.broker.name,
                            expected_run_id=expected_run_id,
                            label=label,
                            actor=actor,
                            reason=reason,
                            now=self.clock.now(),
                        )
                        self.trader.risk.reset_paper_run(
                            s,
                            broker=self.broker.name,
                            snapshot_id=rec.snapshot.snapshot_id,
                            actor=actor,
                            reason=reason,
                        )
                        row = s.get(PaperResetRequest, operation_id)
                        assert row is not None
                        row.stage, row.new_run_id, row.updated_at = (
                            "archived",
                            new.id,
                            self.clock.now(),
                        )
                        new_run_id = new.id
                with self.db.session() as s:
                    if active_run_id(s, "paper", self.broker.name) != new_run_id:
                        raise RiskControlStateError(
                            "The reset's new paper run is no longer active."
                        )
                self._flat(self.trader._reconcile_account(actor))
                with self.db.session() as s:
                    row = s.get(PaperResetRequest, operation_id)
                    assert row is not None
                    row.status, row.stage, row.updated_at = (
                        "completed",
                        "completed",
                        self.clock.now(),
                    )
                    AuditRepository(s).record(
                        actor,
                        "paper_reset.completed",
                        self.clock.now(),
                        "paper_reset",
                        operation_id,
                        {
                            "reason": reason,
                            "new_run_id": new_run_id,
                            "autopilot_remains_paused": True,
                            "cash_not_reset": True,
                        },
                    )
                    return request_dict(row)
        except Exception as exc:
            message = redact(f"{type(exc).__name__}: {exc}")[:1500]
            with self.db.session() as s:
                row = s.get(PaperResetRequest, operation_id)
                assert row is not None
                row.status, row.error, row.updated_at = "failed", message, self.clock.now()
                AuditRepository(s).record(
                    actor,
                    "paper_reset.failed",
                    self.clock.now(),
                    "paper_reset",
                    operation_id,
                    {"reason": reason, "error": message, "stage": row.stage},
                )
            log.error("Paper reset stopped; entries remain paused", extra={"error": message})
            safe_emit(
                self.trader.events,
                EventKind.AUTOPILOT,
                "Paper account reset needs attention",
                message + " Entries remain blocked. Review broker health and open positions "
                "before retrying the pending reset in Settings.",
                severity=Severity.CRITICAL,
                dedup_key=f"paper-reset:{operation_id}",
                details={"operation_id": operation_id, "reason": message},
            )
            raise

    def _cancel(self, symbol: str, actor: str, reason: str) -> None:
        self.require_paper()
        orders = {
            o.broker_order_id: o
            for top in self.broker.list_orders(status="open")
            for o in top.walk()
            if o.symbol == symbol and not o.is_final
        }
        for order in orders.values():
            self.require_paper()
            current = self.broker.get_order(order.client_order_id)
            if current is not None and current.is_final:
                continue
            try:
                self.broker.cancel_order(order.broker_order_id)
            except BrokerError:
                current = self.broker.get_order(order.client_order_id)
                if current is None or not current.is_final:
                    raise
            with self.db.session() as s:
                AuditRepository(s).record(
                    actor,
                    "paper_reset.order_cancel_requested",
                    self.clock.now(),
                    "broker_order",
                    order.broker_order_id,
                    {"reason": reason, "symbol": symbol, "broker": self.broker.name},
                )
        deadline = time.monotonic() + self.trader.config.execution.cancel_confirm_timeout_seconds
        while orders:
            final = True
            for order in orders.values():
                self.require_paper()
                current = self.broker.get_order(order.client_order_id)
                if current is None or not current.is_final:
                    final = False
                    break
            if final:
                return
            if time.monotonic() >= deadline:
                raise RiskControlStateError(
                    "The paper broker has not confirmed cancellations. Retry after reconciliation."
                )
            self.trader.sleep(0.5)

    def _flatten(
        self,
        operation_id: str,
        created: datetime,
        actor: str,
        reason: str,
    ) -> ReconcileResult:
        rec = self.trader._reconcile_account(actor)
        if rec.status == "failed" or rec.account is None:
            raise RiskControlStateError(
                "The paper broker cannot be reconciled. "
                "Entries stay paused; retry when it recovers."
            )
        positions = self.broker.get_positions()
        if any(p.whole_qty is None or p.qty <= 0 for p in positions):
            raise RiskControlStateError(
                "Fractional or short positions were opened outside this app. No orders were "
                "cancelled. Close them in the paper broker's dashboard, then retry."
            )
        if positions and not self.broker.get_clock().is_open:
            raise RiskControlStateError(
                "Positions can be flattened only while the market is open. "
                "Retry after the next open."
            )
        if positions and not rec.account.can_trade:
            raise RiskControlStateError(
                "The paper broker blocked this account. Resolve the restriction before retrying."
            )
        with self.db.session() as s:
            uncertain = [
                o
                for o in OrderRepository(s).open("paper")
                if (o.broker == self.broker.name and o.status in ("unknown", "pending_submit"))
            ]
        if uncertain:
            raise RiskControlStateError(
                "An order submission is uncertain. Reconciliation must settle it before reset."
            )
        symbols = sorted(
            {p.symbol for p in positions}
            | {
                o.symbol
                for top in self.broker.list_orders(status="open")
                for o in top.walk()
                if not o.is_final
            }
        )
        exited: set[str] = set()
        for symbol in symbols:
            self.require_paper()
            positions = self.broker.get_positions()
            position = next((p for p in positions if p.symbol == symbol), None)
            if position is None:
                self._cancel(symbol, actor, reason)
                continue
            prices, price_info = self.trader._prices([symbol])
            market, info = self.trader.risk.market_state([symbol], self.clock.now(), prices)
            info["prices"] = price_info
            with self.db.session() as s:
                attempt = s.scalar(
                    select(func.count())
                    .select_from(RiskDecisionRecord)
                    .where(
                        RiskDecisionRecord.mode == "paper",
                        RiskDecisionRecord.symbol == symbol,
                        RiskDecisionRecord.evaluated_at >= created,
                    )
                )
                trades = [
                    t
                    for t in TradeRepository(s).open("paper", symbol)
                    if (s.get(Order, t.entry_order_id).broker == self.broker.name)
                ]
            if len(trades) > 1:
                raise RiskControlStateError(
                    f"Multiple positions share {symbol}; review the paper account before resetting."
                )
            trade = trades[0] if trades else None
            strategy = trade.strategy if trade is not None and trade.strategy else "paper_reset"
            ref = f"paper-reset:{operation_id}:{symbol}:{attempt}"
            proposal = OrderProposal(
                symbol=symbol,
                side=OrderSide.SELL,
                intent=OrderIntent.CLOSE,
                reference_price=position.market_price or position.avg_entry_price,
                idempotency_key=order_key("paper", ref, created, self.trader.paper_run_id),
                decided_at=self.clock.now(),
                strategy=strategy,
                requested_qty=position.whole_qty,
            )
            decision, approval = self.trader.risk.decide(
                proposal,
                self.trader.portfolio(self.broker.get_account(), positions),
                market,
                info,
                actor=actor,
                broker=self.broker.name,
            )
            if approval is None:
                raise RiskControlStateError(
                    f"{symbol} risk check {decision['binding_limit']} refused the close. "
                    "No protection was cancelled."
                )
            self._cancel(symbol, actor, reason)
            settled = self.trader._reconcile_account(actor)
            if settled.status == "failed":
                raise RiskControlStateError(
                    "Cancellation was not reconciled. Retry only after the broker is healthy."
                )
            remaining = next((p for p in settled.positions if p.symbol == symbol), None)
            if remaining is None:
                continue
            if remaining.qty != position.qty:
                raise RiskControlStateError(
                    f"{symbol} changed during cancellation. Retry for a fresh risk decision."
                )
            self.require_paper()
            self.trader.gateway.submit(
                approval,
                OrderContext(
                    leg=OrderLeg.EXIT,
                    strategy=strategy,
                    signal_ref=ref,
                    trade_id=trade.id if trade else None,
                    note=f"Paper reset: {reason}"[:500],
                    exit_reason="paper_reset",
                ),
            )
            exited.add(symbol)
        if exited:
            self._await_exits(exited)
        return self.trader._reconcile_account(actor)

    def _await_exits(self, symbols: set[str]) -> None:
        """Wait for submitted market exits to fill before the final reconciliation.

        A real broker fills asynchronously; reconciling at once would still see the
        positions and fail a reset that is succeeding. A timeout is not an error here:
        the final flat check decides, with the same message as before.
        """
        timeout = self.trader.config.execution.cancel_confirm_timeout_seconds * 3
        deadline = time.monotonic() + timeout
        if self.deadline is not None:
            deadline = min(deadline, self.deadline)
        while time.monotonic() < deadline:
            self.require_paper()
            held = {p.symbol for p in self.broker.get_positions()} & symbols
            working = {
                o.symbol
                for top in self.broker.list_orders(status="open")
                for o in top.walk()
                if not o.is_final and o.symbol in symbols
            }
            if not held and not working:
                return
            self.trader.sleep(0.5)

    def _flat(self, rec: ReconcileResult) -> None:
        if rec.status != "ok" or rec.positions or rec.snapshot is None:
            raise RiskControlStateError(
                "The account is not clean and flat yet. "
                "Entries stay paused; retry after reconciliation."
            )
        if self.broker.get_positions() or any(
            not o.is_final for top in self.broker.list_orders(status="open") for o in top.walk()
        ):
            raise RiskControlStateError(
                "Paper positions or working orders remain. "
                "Reset is unfinished; entries stay paused."
            )
        with self.db.session() as s:
            if any(o.broker == self.broker.name for o in OrderRepository(s).open("paper")):
                raise RiskControlStateError(
                    "The order journal has unsettled paper orders. Retry after reconciliation."
                )
            open_trades = s.scalar(
                select(Trade.id)
                .join(Order, Order.id == Trade.entry_order_id)
                .where(
                    Trade.mode == "paper",
                    Trade.status == "open",
                    Order.broker == self.broker.name,
                )
                .limit(1)
            )
            if open_trades is not None:
                raise RiskControlStateError("An open paper trade has not settled in the journal.")
