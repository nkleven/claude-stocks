"""The order gateway: the only code allowed to hand an order to a broker.

``submit`` accepts nothing but a sealed ``ApprovedOrder`` from the risk engine,
verifies the seal and expiry, refuses an idempotency key it has already seen,
and only then calls the broker. There is no other method that reaches a broker,
and architecture tests check that no other module calls ``submit_order`` or
imports ``backend.brokerages``.

Phase 6 adds persistence of submitted keys (the ``orders`` table) so that
duplicate protection survives restarts; until then it is per process.
"""

from __future__ import annotations

import threading

from backend.brokerages.base import Broker, OrderAck, OrderRequest
from backend.core.clock import Clock
from backend.core.errors import DuplicateOrderError
from backend.risk.approval import ApprovedOrder, verify


class OrderGateway:
    def __init__(self, broker: Broker, clock: Clock):
        self._broker = broker
        self._clock = clock
        self._submitted: set[str] = set()
        self._lock = threading.Lock()

    def submit(self, approval: ApprovedOrder) -> OrderAck:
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
        )
        return self._broker.submit_order(request)
