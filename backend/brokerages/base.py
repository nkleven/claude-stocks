"""The interface every broker adapter implements (adapters arrive in Phase 6).

Only ``backend/execution/gateway.py`` may call ``submit_order``; architecture
tests enforce it. An adapter receives an ``OrderRequest`` built from a sealed
risk approval and nothing else.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from backend.core.enums import OrderIntent, OrderSide


@dataclass(frozen=True)
class OrderRequest:
    client_order_id: str  # the approval's idempotency key: the broker rejects repeats
    symbol: str
    side: OrderSide
    intent: OrderIntent
    qty: int
    stop_loss: float | None
    take_profit: float | None
    order_type: str = "market"


@dataclass(frozen=True)
class OrderAck:
    client_order_id: str
    broker_order_id: str
    status: str
    submitted_at: datetime


class Broker(Protocol):
    name: str

    def submit_order(self, request: OrderRequest) -> OrderAck: ...
