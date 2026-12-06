"""The order gateway: the only code allowed to hand an order to a broker.

``submit`` accepts nothing but a sealed ``ApprovedOrder`` from the risk engine,
verifies the seal and expiry, refuses an idempotency key it has already seen,
writes the order to the journal (which refuses a client order id it already
holds, so duplicate protection survives restarts and holds across processes)
and only then calls the broker. There is no other method that reaches
``submit_order``, and architecture tests check that no other module calls it or
imports ``backend.brokerages`` outside ``backend.execution``.

Outcomes are journaled: a refusal as ``rejected`` (nothing was placed); a
failure that leaves open whether the broker got the order as ``unknown``, which
reconciliation settles by asking the broker for the client order id. A crash
during the call leaves ``pending_submit``, settled the same way.
"""

from __future__ import annotations

import threading
from typing import Literal

from backend.brokerages.base import Broker, OrderAck, OrderRequest
from backend.core.clock import Clock
from backend.core.enums import OrderStatus
from backend.core.errors import (
    BrokerAuthError,
    BrokerRejectedError,
    DuplicateOrderError,
)
from backend.execution.journal import OrderContext, OrderJournal
from backend.risk.approval import ApprovedOrder, verify


class OrderGateway:
    def __init__(
        self,
        broker: Broker,
        clock: Clock,
        journal: OrderJournal | None = None,
        entry_time_in_force: Literal["day", "gtc"] = "gtc",
    ):
        self._broker = broker
        self._clock = clock
        self._journal = journal
        self._entry_tif = entry_time_in_force
        self._submitted: set[str] = set()
        self._lock = threading.Lock()

    @property
    def broker_name(self) -> str:
        return self._broker.name

    def submit(self, approval: ApprovedOrder, context: OrderContext | None = None) -> OrderAck:
        order = verify(approval, self._clock.now())
        with self._lock:
            if order.idempotency_key in self._submitted:
                raise DuplicateOrderError(
                    f"order {order.idempotency_key} was already submitted; not sending it again"
                )
            self._submitted.add(order.idempotency_key)
        request = OrderRequest(
            client_order_id=order.idempotency_key,
            symbol=order.symbol,
            side=order.side,
            intent=order.intent,
            qty=order.qty,
            stop_loss=order.stop,
            take_profit=order.target,
            # A protected entry is good-till-canceled so its stop outlives the
            # session; an unprotected (exit) order is a day order.
            time_in_force=self._entry_tif if order.stop is not None else "day",
        )
        if self._journal is None:
            return self._broker.submit_order(request)
        order_id = self._journal.reserve(request, order, context or OrderContext())
        try:
            ack = self._broker.submit_order(request)
        except (BrokerRejectedError, BrokerAuthError, ValueError) as exc:
            self._journal.record_failure(order_id, OrderStatus.REJECTED, str(exc))
            raise
        except Exception as exc:
            # Anything else may have happened after the broker got the order.
            self._journal.record_failure(
                order_id, OrderStatus.UNKNOWN, f"{type(exc).__name__}: {exc}"
            )
            raise
        self._journal.record_ack(order_id, ack)
        return ack
