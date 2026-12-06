"""The interface every broker adapter implements.

Only ``backend/execution/gateway.py`` may call ``submit_order``; architecture
tests enforce it, and only ``backend.execution`` may import this package. An
adapter receives an ``OrderRequest`` built from a sealed risk approval and
nothing else.

Idempotency contract: ``client_order_id`` identifies an order at the broker.
Submitting an id the broker already has must return that existing order and
never place a second one (Alpaca rejects the repeat; the adapter then looks the
order up). Reads (account, positions, orders) are safe to retry; a submission
is retried only after a lookup shows the broker does not have it.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal, Protocol

from backend.core.enums import FINAL_ORDER_STATUSES, OrderIntent, OrderSide, OrderStatus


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
    # Protective legs must outlive the session they were placed in, so bracket
    # orders are good-till-canceled; simple exits are day orders.
    time_in_force: Literal["day", "gtc"] = "day"

    @property
    def order_class(self) -> str:
        if self.stop_loss is not None and self.take_profit is not None:
            return "bracket"
        if self.stop_loss is not None:
            return "oto"
        return "simple"


@dataclass(frozen=True)
class BrokerOrder:
    """An order as the broker reports it. ``status`` is normalized; ``raw_status``
    is the broker's own word for it. Quantities are whole shares."""

    broker_order_id: str
    client_order_id: str
    symbol: str
    side: OrderSide
    qty: int
    filled_qty: int
    filled_avg_price: float | None
    order_type: str  # market, limit, stop, stop_limit
    order_class: str  # simple, bracket, oto, oco
    time_in_force: str
    status: OrderStatus
    raw_status: str
    limit_price: float | None = None
    stop_price: float | None = None
    submitted_at: datetime | None = None
    updated_at: datetime | None = None
    filled_at: datetime | None = None
    legs: tuple[BrokerOrder, ...] = ()

    @property
    def is_final(self) -> bool:
        return self.status in FINAL_ORDER_STATUSES

    def walk(self) -> list[BrokerOrder]:
        """This order and its legs."""
        out = [self]
        for leg in self.legs:
            out.extend(leg.walk())
        return out


@dataclass(frozen=True)
class OrderAck:
    client_order_id: str
    broker_order_id: str
    status: str
    submitted_at: datetime
    order: BrokerOrder | None = None
    # True when the broker already had this client_order_id (a repeat submission
    # returned the existing order instead of placing a new one).
    existing: bool = False


@dataclass(frozen=True)
class BrokerAccount:
    account_id: str
    status: str
    currency: str
    equity: float
    cash: float
    buying_power: float
    long_market_value: float
    short_market_value: float
    pattern_day_trader: bool
    daytrade_count: int
    trading_blocked: bool
    account_blocked: bool
    as_of: datetime
    extra: dict[str, object] = field(default_factory=dict)

    @property
    def gross_exposure(self) -> float:
        return abs(self.long_market_value) + abs(self.short_market_value)

    @property
    def can_trade(self) -> bool:
        return self.status.upper() == "ACTIVE" and not (
            self.trading_blocked or self.account_blocked
        )

    def valid(self) -> bool:
        return (
            all(math.isfinite(x) for x in (self.equity, self.cash, self.buying_power))
            and self.buying_power >= 0
        )


@dataclass(frozen=True)
class BrokerPosition:
    symbol: str
    qty: float  # signed: negative for a short; fractional only if placed elsewhere
    avg_entry_price: float
    market_price: float | None
    market_value: float | None

    @property
    def whole_qty(self) -> int | None:
        return int(self.qty) if float(self.qty).is_integer() else None


@dataclass(frozen=True)
class MarketClock:
    ts: datetime
    is_open: bool
    next_open: datetime | None
    next_close: datetime | None


class Broker(Protocol):
    name: str
    paper: bool

    def submit_order(self, request: OrderRequest) -> OrderAck: ...

    def get_order(self, client_order_id: str) -> BrokerOrder | None: ...

    def list_orders(
        self,
        *,
        status: Literal["open", "closed", "all"] = "open",
        after: datetime | None = None,
        limit: int = 500,
    ) -> list[BrokerOrder]: ...

    def cancel_order(self, broker_order_id: str) -> None: ...

    def get_account(self) -> BrokerAccount: ...

    def get_positions(self) -> list[BrokerPosition]: ...

    def get_clock(self) -> MarketClock: ...

    def close(self) -> None: ...


def price_increment(price: float) -> float:
    """US equities: sub-penny prices are refused at $1 and above."""
    return 0.01 if price >= 1.0 else 0.0001


def round_stop(stop: float, side: OrderSide) -> float:
    """Round a protective stop to a valid increment *toward* the entry, so the
    risk actually taken is never larger than the risk the engine approved.
    ``side`` is the entry side: a long's stop rounds up, a short's rounds down."""
    inc = price_increment(stop)
    steps = stop / inc
    n = math.ceil(steps - 1e-9) if side is OrderSide.BUY else math.floor(steps + 1e-9)
    return round(n * inc, 4)


def round_price(price: float) -> float:
    inc = price_increment(price)
    return round(round(price / inc) * inc, 4)
