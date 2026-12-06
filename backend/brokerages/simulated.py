"""A simulated broker for tests and local demonstrations. It is not a market.

* Market orders fill at once at the price from ``price_of`` (no partial fills),
  moved against the order by ``slippage_bps``. No price: the order is rejected.
* Brackets and one-triggers-other orders get open stop-loss / take-profit legs
  once the entry fills. ``process()`` checks open legs against current prices:
  a sell stop fills at the price when the price is at or below the stop, a
  sell limit at the limit when the price is at or above it; one leg filling
  cancels the other.
* Cash account: buying power is cash, no margin and no short selling. Shares
  held by open sell orders cannot be sold again (as at Alpaca), so an exit must
  cancel a position's protective legs first.
* A repeated ``client_order_id`` returns the existing order, never a new one.
* ``state_path`` (optional) keeps the account in a JSON file across restarts;
  without it the account lives and dies with the process. With a file, every
  operation re-reads it under an exclusive OS lock (``<file>.lock``) and a change
  is written back before the lock is released, so several processes (the API
  and the worker) can share one simulated account.
* ``fault`` (tests): called with ``("before_submit" | "after_submit", request)``;
  raising from it simulates a crash or a lost connection at that point.

Orders are stored in Alpaca's JSON shape and read with the Alpaca adapter's
parser, so both adapters report orders identically.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

try:  # POSIX: a lock shared by every process using the same state file
    import fcntl
except ImportError:  # pragma: no cover - Windows: one process per state file
    fcntl = None  # type: ignore[assignment]

from backend.brokerages.alpaca import parse_order, round_price, round_stop
from backend.brokerages.base import (
    BrokerAccount,
    BrokerOrder,
    BrokerPosition,
    MarketClock,
    OrderAck,
    OrderRequest,
)
from backend.core.calendar import TradingCalendar
from backend.core.clock import Clock, ensure_utc
from backend.core.enums import OrderSide
from backend.core.errors import BrokerRejectedError

_OPEN = {"new", "accepted", "held", "pending_new", "partially_filled"}

Fault = Callable[[str, OrderRequest], None]


class SimulatedBroker:
    name = "simulated"

    def __init__(
        self,
        *,
        clock: Clock,
        calendar: TradingCalendar,
        price_of: Callable[[str], float | None],
        starting_cash: float = 100_000.0,
        slippage_bps: float = 0.0,
        state_path: Path | str | None = None,
        fault: Fault | None = None,
        paper: bool = True,
    ):
        if starting_cash <= 0:
            raise ValueError("starting cash must be positive")
        self.paper = paper
        self.clock = clock
        self.calendar = calendar
        self.price_of = price_of
        self.slippage_bps = slippage_bps
        self.state_path = Path(state_path) if state_path else None
        self.fault = fault
        self.account_id = f"SIM-{uuid.uuid4().hex[:8]}"
        self.cash = float(starting_cash)
        self.positions: dict[str, dict[str, float]] = {}
        self.orders: dict[str, dict[str, Any]] = {}  # broker id -> Alpaca-shaped order
        self.by_client: dict[str, str] = {}
        self.submissions = 0  # orders actually placed (repeats excluded)
        self._lock = threading.RLock()
        if self.state_path is not None:
            with self._state(write=True):  # creates the file for a new account
                pass

    # -- persistence -----------------------------------------------------------------

    @contextmanager
    def _state(self, *, write: bool = False) -> Iterator[None]:
        """Hold the account for one operation: the thread lock, plus (with a state
        file) the file lock, a fresh read of the file, and a write-back of the
        changes when ``write`` and the operation completes."""
        with self._lock:
            if self.state_path is None:
                yield
                return
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            lock_path = self.state_path.with_name(self.state_path.name + ".lock")
            with open(lock_path, "a+") as fh:
                if fcntl is not None:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
                try:
                    if self.state_path.exists():
                        self._load()
                    yield
                    if write:
                        self._save()
                finally:
                    if fcntl is not None:
                        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)

    def _load(self) -> None:
        assert self.state_path is not None
        data = json.loads(self.state_path.read_text())
        self.account_id = data["account_id"]
        self.cash = float(data["cash"])
        self.positions = data["positions"]
        self.orders = data["orders"]
        self.by_client = {o["client_order_id"]: oid for oid, o in self.orders.items()}
        self.submissions = int(data.get("submissions", 0))

    def _save(self) -> None:
        if self.state_path is None:
            return
        data = {
            "account_id": self.account_id,
            "cash": self.cash,
            "positions": self.positions,
            "orders": self.orders,
            "submissions": self.submissions,
        }
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.state_path.parent, prefix=".sim-broker-")
        with os.fdopen(fd, "w") as fh:
            json.dump(data, fh)
        os.replace(tmp, self.state_path)

    def close(self) -> None:
        """Nothing to flush: every change is written when it is made."""

    # -- helpers ---------------------------------------------------------------------

    def _now(self) -> str:
        return self.clock.now().isoformat()

    def _price(self, symbol: str) -> float | None:
        p = self.price_of(symbol)
        return float(p) if p is not None and p > 0 else None

    def _out(self, oid: str) -> BrokerOrder:
        o = dict(self.orders[oid])
        o["legs"] = [self._raw_nested(leg) for leg in o.get("legs", [])]
        return parse_order(o)

    def _raw_nested(self, oid: str) -> dict[str, Any]:
        o = dict(self.orders[oid])
        o["legs"] = [self._raw_nested(leg) for leg in o.get("legs", [])]
        return o

    def _held_for_sells(self, symbol: str) -> float:
        return sum(
            float(o["qty"]) - float(o["filled_qty"])
            for o in self.orders.values()
            if o["symbol"] == symbol
            and o["side"] == "sell"
            and o["status"] in _OPEN
            # the two legs of one bracket hold the same shares once (OCO)
            and o.get("type") != "limit"
        )

    def _new_order(self, **fields: Any) -> dict[str, Any]:
        oid = uuid.uuid4().hex
        o = {
            "id": oid,
            "client_order_id": fields.pop("client_order_id", None) or uuid.uuid4().hex,
            "filled_qty": "0",
            "filled_avg_price": None,
            "limit_price": None,
            "stop_price": None,
            "submitted_at": self._now(),
            "updated_at": self._now(),
            "filled_at": None,
            "legs": [],
            "parent": None,
            **fields,
        }
        self.orders[oid] = o
        self.by_client[o["client_order_id"]] = oid
        return o

    def _fill(self, o: dict[str, Any], price: float) -> None:
        qty = float(o["qty"])
        sign = 1 if o["side"] == "buy" else -1
        pos = self.positions.get(o["symbol"], {"qty": 0.0, "avg": 0.0})
        new_qty = pos["qty"] + sign * qty
        if sign > 0:
            pos["avg"] = (pos["avg"] * pos["qty"] + price * qty) / new_qty if new_qty else 0.0
        pos["qty"] = new_qty
        if abs(new_qty) < 1e-9:
            self.positions.pop(o["symbol"], None)
        else:
            self.positions[o["symbol"]] = pos
        self.cash -= sign * qty * price
        now = self._now()
        o.update(
            status="filled",
            filled_qty=o["qty"],
            filled_avg_price=f"{price:.4f}",
            filled_at=now,
            updated_at=now,
        )

    def _cancel(self, o: dict[str, Any]) -> None:
        o.update(status="canceled", updated_at=self._now(), canceled_at=self._now())

    # -- Broker interface ------------------------------------------------------------

    def submit_order(self, request: OrderRequest) -> OrderAck:
        with self._state(write=True):
            existing = self.by_client.get(request.client_order_id)
            if existing is not None:
                order = self._out(existing)
                return OrderAck(
                    order.client_order_id,
                    order.broker_order_id,
                    order.status.value,
                    order.submitted_at or self.clock.now(),
                    order,
                    existing=True,
                )
            if self.fault is not None:
                self.fault("before_submit", request)
            ack = self._place(request)
        if self.fault is not None:
            # After the broker has the order: a crash or lost reply here leaves the
            # caller without an acknowledgement for an order that exists.
            self.fault("after_submit", request)
        return ack

    def _place(self, request: OrderRequest) -> OrderAck:
        if request.qty <= 0:
            raise BrokerRejectedError(self.name, "qty must be positive", status_code=422)
        if request.order_type != "market":
            raise BrokerRejectedError(self.name, "only market orders are simulated")
        price = self._price(request.symbol)
        if price is None:
            raise BrokerRejectedError(self.name, f"no price for {request.symbol}", status_code=422)
        slip = self.slippage_bps / 10_000
        fill = price * (1 + slip) if request.side is OrderSide.BUY else price * (1 - slip)
        held = self.positions.get(request.symbol, {"qty": 0.0})["qty"]
        if request.side is OrderSide.BUY:
            if request.qty * fill > self.cash + 1e-9:
                raise BrokerRejectedError(self.name, "insufficient buying power", status_code=403)
        else:
            available = held - self._held_for_sells(request.symbol)
            if request.qty > available + 1e-9:
                raise BrokerRejectedError(
                    self.name,
                    f"insufficient qty available for order (requested: {request.qty}, "
                    f"available: {max(0.0, available):g})",
                    status_code=403,
                )
        cls = request.order_class
        o = self._new_order(
            client_order_id=request.client_order_id,
            symbol=request.symbol,
            side=request.side.value,
            qty=str(request.qty),
            type="market",
            order_class=cls if cls != "simple" else "",
            time_in_force=request.time_in_force,
            status="new",
        )
        self.submissions += 1
        self._fill(o, fill)
        if cls != "simple":
            exit_side = "sell" if request.side is OrderSide.BUY else "buy"
            assert request.stop_loss is not None
            legs = []
            if request.take_profit is not None:
                tp = self._new_order(
                    symbol=request.symbol,
                    side=exit_side,
                    qty=str(request.qty),
                    type="limit",
                    order_class=cls,
                    time_in_force=request.time_in_force,
                    status="new",
                    limit_price=f"{round_price(request.take_profit):.4f}",
                    parent=o["id"],
                )
                legs.append(tp["id"])
            sl = self._new_order(
                symbol=request.symbol,
                side=exit_side,
                qty=str(request.qty),
                type="stop",
                order_class=cls,
                time_in_force=request.time_in_force,
                status="new",
                stop_price=f"{round_stop(request.stop_loss, request.side):.4f}",
                parent=o["id"],
            )
            legs.append(sl["id"])
            o["legs"] = legs
        out = self._out(o["id"])
        return OrderAck(
            out.client_order_id,
            out.broker_order_id,
            out.status.value,
            out.submitted_at or self.clock.now(),
            out,
        )

    def process(self) -> list[str]:
        """Trigger open legs at current prices. Returns the ids of filled legs."""
        filled: list[str] = []
        with self._state(write=True):
            for oid, o in list(self.orders.items()):
                if o["status"] not in _OPEN or o.get("parent") is None:
                    continue
                price = self._price(o["symbol"])
                if price is None:
                    continue
                hit = None
                if o["type"] == "stop" and o["side"] == "sell" and price <= float(o["stop_price"]):
                    hit = price
                elif o["type"] == "stop" and o["side"] == "buy" and price >= float(o["stop_price"]):
                    hit = price
                elif (
                    o["type"] == "limit"
                    and o["side"] == "sell"
                    and price >= float(o["limit_price"])
                ):
                    hit = float(o["limit_price"])
                elif (
                    o["type"] == "limit" and o["side"] == "buy" and price <= float(o["limit_price"])
                ):
                    hit = float(o["limit_price"])
                if hit is None:
                    continue
                self._fill(o, hit)
                filled.append(oid)
                for sibling in self.orders[o["parent"]]["legs"]:
                    if sibling != oid and self.orders[sibling]["status"] in _OPEN:
                        self._cancel(self.orders[sibling])
        return filled

    def get_order(self, client_order_id: str) -> BrokerOrder | None:
        with self._state():
            oid = self.by_client.get(client_order_id)
            return self._out(oid) if oid is not None else None

    def list_orders(
        self,
        *,
        status: Literal["open", "closed", "all"] = "open",
        after: datetime | None = None,
        limit: int = 500,
    ) -> list[BrokerOrder]:
        with self._state():
            out = []
            for oid, o in self.orders.items():
                if o.get("parent") is not None:
                    continue  # legs are nested under their parent
                tree = [o] + [self.orders[x] for x in o.get("legs", [])]
                is_open = any(x["status"] in _OPEN for x in tree)
                if (status == "open" and not is_open) or (status == "closed" and is_open):
                    continue
                if after is not None and datetime.fromisoformat(o["submitted_at"]) <= ensure_utc(
                    after
                ):
                    continue
                out.append(self._out(oid))
            out.sort(key=lambda b: (b.submitted_at or self.clock.now(), b.broker_order_id))
            return out[:limit]

    def cancel_order(self, broker_order_id: str) -> None:
        with self._state(write=True):
            o = self.orders.get(broker_order_id)
            if o is None:
                raise BrokerRejectedError(self.name, "order not found", status_code=404)
            if o["status"] not in _OPEN:
                raise BrokerRejectedError(self.name, "order is not cancelable", status_code=422)
            self._cancel(o)
            for leg in o.get("legs", []):
                if self.orders[leg]["status"] in _OPEN:
                    self._cancel(self.orders[leg])

    def get_account(self) -> BrokerAccount:
        with self._state():
            long_value = short_value = 0.0
            for symbol, pos in self.positions.items():
                price = self._price(symbol) or pos["avg"]
                value = pos["qty"] * price
                if value >= 0:
                    long_value += value
                else:
                    short_value += value
            equity = self.cash + long_value + short_value
            return BrokerAccount(
                account_id=self.account_id,
                status="ACTIVE",
                currency="USD",
                equity=equity,
                cash=self.cash,
                buying_power=max(0.0, self.cash),
                long_market_value=long_value,
                short_market_value=short_value,
                pattern_day_trader=False,
                daytrade_count=0,
                trading_blocked=False,
                account_blocked=False,
                as_of=self.clock.now(),
                extra={"simulated": True},
            )

    def get_positions(self) -> list[BrokerPosition]:
        with self._state():
            out = []
            for symbol, pos in sorted(self.positions.items()):
                price = self._price(symbol)
                out.append(
                    BrokerPosition(
                        symbol=symbol,
                        qty=pos["qty"],
                        avg_entry_price=pos["avg"],
                        market_price=price,
                        market_value=pos["qty"] * price if price is not None else None,
                    )
                )
            return out

    def get_clock(self) -> MarketClock:
        now = self.clock.now()
        d = self.calendar.local_date(now)
        is_open = False
        if self.calendar.is_session(d):
            s = self.calendar.session(d)
            is_open = s.open <= now < s.close
        return MarketClock(ts=now, is_open=is_open, next_open=None, next_close=None)
