"""The order journal: every order is written to the database *before* the broker
is called, and updated from what the broker reports.

Why write first: if the process dies after the broker accepted an order but
before the acknowledgement was stored, the ``pending_submit`` row is still
there. Reconciliation then asks the broker for that client order id and records
what it finds; nothing is ever sent again under a new id. Because
``client_order_id`` is unique in the table, an order that was journaled once
can never be journaled, and therefore never be sent, a second time: duplicate
protection survives restarts and holds across processes.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from sqlalchemy.exc import IntegrityError

from backend.brokerages.base import BrokerOrder, OrderAck, OrderRequest
from backend.core.clock import Clock
from backend.core.enums import OrderIntent, OrderLeg, OrderStatus
from backend.core.errors import DuplicateOrderError
from backend.core.logging import get_logger, redact
from backend.database.models import Order
from backend.database.repositories.paper_runs import active_run_id
from backend.database.repositories.system import AuditRepository
from backend.database.repositories.trading import OrderRepository
from backend.database.session import Database
from backend.risk.approval import ApprovedOrder

log = get_logger(__name__)


@dataclass(frozen=True)
class OrderContext:
    """Labels for the journal. They describe an order; they never change it (the
    order itself is built only from the sealed approval)."""

    leg: OrderLeg = OrderLeg.ENTRY
    strategy: str | None = None
    signal_id: int | None = None
    signal_ref: str | None = None
    trade_id: int | None = None
    note: str | None = None
    watchlist_id: int | None = None
    scanner_candidate_id: int | None = None
    watchlist_source: dict[str, Any] | None = None
    exit_reason: Literal["paper_reset"] | None = None


def leg_of(order: BrokerOrder) -> OrderLeg:
    return OrderLeg.STOP_LOSS if order.order_type.startswith("stop") else OrderLeg.TAKE_PROFIT


class OrderJournal:
    def __init__(self, db: Database, clock: Clock, mode: str, broker: str):
        if mode not in ("paper", "live"):
            raise ValueError("mode must be 'paper' or 'live'")
        self.db = db
        self.clock = clock
        self.mode = mode
        self.broker = broker

    # -- before the broker call ----------------------------------------------------------

    def reserve(self, request: OrderRequest, approval: ApprovedOrder, context: OrderContext) -> int:
        now = self.clock.now()
        try:
            with self.db.session() as s:
                repo = OrderRepository(s)
                if repo.by_client_id(request.client_order_id) is not None:
                    raise DuplicateOrderError(
                        f"order {request.client_order_id} is already in the journal; "
                        "not sending it again"
                    )
                row = repo.add(
                    mode=self.mode,
                    broker=self.broker,
                    paper_run_id=active_run_id(s, self.mode, self.broker),
                    client_order_id=request.client_order_id,
                    leg=context.leg.value,
                    decision_id=approval.decision_id,
                    signal_id=context.signal_id,
                    signal_ref=context.signal_ref,
                    watchlist_id=context.watchlist_id,
                    scanner_candidate_id=context.scanner_candidate_id,
                    trade_id=context.trade_id,
                    strategy=context.strategy,
                    symbol=request.symbol,
                    side=request.side.value,
                    intent=request.intent.value,
                    qty=request.qty,
                    order_type=request.order_type,
                    order_class=request.order_class,
                    time_in_force=request.time_in_force,
                    stop_price=request.stop_loss,
                    limit_price=request.take_profit,
                    status=OrderStatus.PENDING_SUBMIT.value,
                    filled_qty=0,
                    details={
                        "approval": {
                            "decision_id": approval.decision_id,
                            "config_sha256": approval.config_sha256,
                            "approved_at": approval.approved_at.isoformat(),
                            "expires_at": approval.expires_at.isoformat(),
                        },
                        **({"note": context.note} if context.note else {}),
                        **({"exit_reason": context.exit_reason} if context.exit_reason else {}),
                        **(
                            {"watchlist": context.watchlist_source}
                            if context.watchlist_source
                            else {}
                        ),
                    },
                    created_at=now,
                    updated_at=now,
                )
                return row.id
        except IntegrityError:
            # Another process journaled the same client order id at the same moment.
            raise DuplicateOrderError(
                f"order {request.client_order_id} is already in the journal"
            ) from None

    # -- after the broker call -----------------------------------------------------------

    def record_ack(self, order_id: int, ack: OrderAck) -> None:
        now = self.clock.now()
        with self.db.session() as s:
            repo = OrderRepository(s)
            row = repo.lock(order_id)
            row.broker_order_id = ack.broker_order_id
            row.submitted_at = ack.submitted_at
            if ack.order is not None:
                self.apply(s, row, ack.order, now)
            else:
                row.status = OrderStatus.SUBMITTED.value
                row.broker_status = ack.status
                row.updated_at = now
            AuditRepository(s).record(
                "system",
                "order.submitted",
                now,
                "order",
                row.id,
                {
                    "client_order_id": row.client_order_id,
                    "broker_order_id": row.broker_order_id,
                    "symbol": row.symbol,
                    "side": row.side,
                    "qty": row.qty,
                    "leg": row.leg,
                    "status": row.status,
                    "existing_at_broker": ack.existing,
                    "mode": self.mode,
                },
            )

    def record_failure(self, order_id: int, status: OrderStatus, error: str) -> None:
        now = self.clock.now()
        text = redact(error)[:1000]
        with self.db.session() as s:
            row = OrderRepository(s).lock(order_id)
            row.status = status.value
            row.error = text
            row.updated_at = now
            if status.is_final:
                row.closed_at = now
            AuditRepository(s).record(
                "system",
                f"order.{status.value}",
                now,
                "order",
                row.id,
                {
                    "client_order_id": row.client_order_id,
                    "symbol": row.symbol,
                    "error": text,
                    "mode": self.mode,
                },
            )
        level = log.error if status is OrderStatus.UNKNOWN else log.warning
        level(
            "order not placed" if status.is_final else "order state unknown",
            extra={"order_id": order_id, "status": status.value, "error": text},
        )

    # -- updates from the broker (acknowledgements and reconciliation) -------------------

    def apply(self, s: Any, row: Order, bo: BrokerOrder, now: datetime) -> bool:
        """Copy the broker's view of an order (and its legs) onto the journal.
        Returns True if anything changed."""
        before = (row.status, row.filled_qty, row.filled_avg_price, row.broker_status)
        row.broker_order_id = row.broker_order_id or bo.broker_order_id
        row.broker_status = bo.raw_status
        row.status = bo.status.value
        row.filled_qty = min(bo.filled_qty, row.qty)
        row.filled_avg_price = bo.filled_avg_price
        row.filled_at = bo.filled_at or row.filled_at
        row.submitted_at = row.submitted_at or bo.submitted_at
        if bo.is_final and row.closed_at is None:
            row.closed_at = bo.updated_at or now
        changed = before != (row.status, row.filled_qty, row.filled_avg_price, row.broker_status)
        if changed:
            row.updated_at = now
        repo = OrderRepository(s)
        for leg in bo.legs:
            changed |= self._apply_leg(repo, row, leg, now)
        return changed

    def _apply_leg(self, repo: OrderRepository, parent: Order, leg: BrokerOrder, now) -> bool:
        row = repo.by_broker_id(self.broker, leg.broker_order_id)
        if row is None:
            row = repo.add(
                mode=self.mode,
                broker=self.broker,
                paper_run_id=parent.paper_run_id,
                client_order_id=leg.client_order_id
                or f"{parent.client_order_id}:{leg.broker_order_id}",
                broker_order_id=leg.broker_order_id,
                parent_id=parent.id,
                leg=leg_of(leg).value,
                decision_id=parent.decision_id,
                signal_ref=parent.signal_ref,
                watchlist_id=parent.watchlist_id,
                scanner_candidate_id=parent.scanner_candidate_id,
                trade_id=parent.trade_id,
                strategy=parent.strategy,
                symbol=leg.symbol,
                side=leg.side.value,
                intent=OrderIntent.CLOSE.value,
                qty=max(leg.qty, 1),
                order_type=leg.order_type,
                order_class=leg.order_class or parent.order_class,
                time_in_force=leg.time_in_force or parent.time_in_force,
                stop_price=leg.stop_price,
                limit_price=leg.limit_price,
                status=leg.status.value,
                broker_status=leg.raw_status,
                filled_qty=0,
                details={},
                created_at=now,
                submitted_at=leg.submitted_at,
                updated_at=now,
            )
            changed = True
        else:
            changed = False
        return self.apply(repo.s, row, leg, now) or changed
