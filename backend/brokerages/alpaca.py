"""Alpaca Trading API v2 (https://docs.alpaca.markets/reference/).

Paper and live accounts are different hosts with different API keys:
``https://paper-api.alpaca.markets`` and ``https://api.alpaca.markets``. Which
one an adapter talks to is fixed when it is built (``paper=True/False``) from
separate settings; nothing switches it later.

Entries are sent as bracket orders (market entry, stop-loss leg, take-profit
leg) or, with a stop only, as one-triggers-other orders. Brackets are
good-till-canceled so the protective stop outlives the session (Alpaca cancels
GTC orders after 90 days). Stops are rounded toward the entry to a valid price
increment, so the risk taken never exceeds the risk approved.

Submission is idempotent through ``client_order_id``: Alpaca refuses a repeated
id (HTTP 422), and the adapter then returns the order it already has. After an
ambiguous failure (timeout, dropped connection, 5xx) the adapter looks the
order up by client order id before sending again; if it cannot find out, it
raises ``OrderStateUnknownError`` and reconciliation settles it later.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from backend.brokerages.base import (
    BrokerAccount,
    BrokerOrder,
    BrokerPosition,
    MarketClock,
    OrderAck,
    OrderRequest,
    round_price,
    round_stop,
)
from backend.brokerages.http import BrokerHTTPClient
from backend.core.clock import Clock, ensure_utc
from backend.core.enums import OrderSide, OrderStatus
from backend.core.errors import (
    BrokerAuthError,
    BrokerError,
    BrokerRejectedError,
    BrokerUnavailableError,
    OrderStateUnknownError,
)
from backend.core.logging import get_logger

log = get_logger(__name__)

PAPER_URL = "https://paper-api.alpaca.markets"
LIVE_URL = "https://api.alpaca.markets"
LIVE_HOST = "api.alpaca.markets"

_STATUS = {
    "filled": OrderStatus.FILLED,
    "partially_filled": OrderStatus.PARTIALLY_FILLED,
    "canceled": OrderStatus.CANCELED,
    "expired": OrderStatus.EXPIRED,
    "rejected": OrderStatus.REJECTED,
    "replaced": OrderStatus.CANCELED,  # superseded by another order (we never replace)
}
# Everything else (new, accepted, pending_new, held, done_for_day, pending_cancel,
# pending_replace, accepted_for_bidding, stopped, suspended, calculated) is open.

MAX_SUBMIT_ATTEMPTS = 3
MAX_ORDER_PAGES = 50


def parse_ts(value: str | None) -> datetime | None:
    """RFC 3339 with up to nanosecond precision, to aware UTC."""
    if not value:
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    if "." in text:
        head, _, rest = text.partition(".")
        i = 0
        while i < len(rest) and rest[i].isdigit():
            i += 1
        text = f"{head}.{rest[:i][:6].ljust(6, '0')}{rest[i:]}"
    return ensure_utc(datetime.fromisoformat(text))


def _float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    return float(value)


def _qty(value: Any) -> int:
    if value is None or value == "":
        return 0
    q = float(value)
    return int(q)  # whole shares only; a fraction (placed elsewhere) is truncated


def _iso(dt: datetime) -> str:
    return ensure_utc(dt).isoformat().replace("+00:00", "Z")


def parse_order(o: dict[str, Any]) -> BrokerOrder:
    raw = str(o.get("status") or "")
    return BrokerOrder(
        broker_order_id=str(o["id"]),
        client_order_id=str(o.get("client_order_id") or ""),
        symbol=str(o["symbol"]).upper(),
        side=OrderSide(str(o["side"]).lower()),
        qty=_qty(o.get("qty")),
        filled_qty=_qty(o.get("filled_qty")),
        filled_avg_price=_float(o.get("filled_avg_price")),
        order_type=str(o.get("order_type") or o.get("type") or "market"),
        order_class=str(o.get("order_class") or "simple"),
        time_in_force=str(o.get("time_in_force") or ""),
        status=_STATUS.get(raw, OrderStatus.SUBMITTED),
        raw_status=raw,
        limit_price=_float(o.get("limit_price")),
        stop_price=_float(o.get("stop_price")),
        submitted_at=parse_ts(o.get("submitted_at") or o.get("created_at")),
        updated_at=parse_ts(o.get("updated_at")),
        filled_at=parse_ts(o.get("filled_at")),
        legs=tuple(parse_order(leg) for leg in o.get("legs") or ()),
    )


def order_body(request: OrderRequest) -> dict[str, Any]:
    if request.qty <= 0:
        raise ValueError("order quantity must be positive")
    if request.order_type != "market":
        raise ValueError("only market entries and exits are supported")
    body: dict[str, Any] = {
        "symbol": request.symbol,
        "qty": str(request.qty),
        "side": request.side.value,
        "type": "market",
        "time_in_force": request.time_in_force,
        "client_order_id": request.client_order_id,
    }
    cls = request.order_class
    if cls != "simple":
        body["order_class"] = cls
        assert request.stop_loss is not None
        body["stop_loss"] = {"stop_price": f"{round_stop(request.stop_loss, request.side):.4f}"}
        if request.take_profit is not None:
            body["take_profit"] = {"limit_price": f"{round_price(request.take_profit):.4f}"}
    return body


class AlpacaBroker:
    name = "alpaca"

    def __init__(
        self,
        *,
        key_id: str,
        secret_key: str,
        paper: bool,
        base_url: str,
        clock: Clock,
        timeout: float = 30.0,
        max_retries: int = 4,
        http: BrokerHTTPClient | None = None,
    ):
        self.paper = paper
        self.clock = clock
        self.base_url = base_url
        self.http = http or BrokerHTTPClient(
            self.name,
            base_url,
            headers={"APCA-API-KEY-ID": key_id, "APCA-API-SECRET-KEY": secret_key},
            timeout=timeout,
            max_retries=max_retries,
        )

    def close(self) -> None:
        self.http.close()

    # -- reads -----------------------------------------------------------------------

    def get_account(self) -> BrokerAccount:
        a = self.http.get("/v2/account")
        return BrokerAccount(
            account_id=str(a.get("id") or a.get("account_number") or ""),
            status=str(a.get("status") or ""),
            currency=str(a.get("currency") or "USD"),
            equity=float(a["equity"]),
            cash=float(a["cash"]),
            buying_power=float(a["buying_power"]),
            long_market_value=float(a.get("long_market_value") or 0.0),
            short_market_value=float(a.get("short_market_value") or 0.0),
            pattern_day_trader=bool(a.get("pattern_day_trader")),
            daytrade_count=int(a.get("daytrade_count") or 0),
            trading_blocked=bool(a.get("trading_blocked")),
            account_blocked=bool(a.get("account_blocked")),
            as_of=self.clock.now(),
            extra={
                k: a.get(k)
                for k in ("account_number", "last_equity", "multiplier", "shorting_enabled")
                if k in a
            },
        )

    def get_positions(self) -> list[BrokerPosition]:
        out = []
        for p in self.http.get("/v2/positions") or []:
            qty = abs(float(p["qty"]))
            if str(p.get("side") or "long").lower() == "short":
                qty = -qty
            out.append(
                BrokerPosition(
                    symbol=str(p["symbol"]).upper(),
                    qty=qty,
                    avg_entry_price=float(p["avg_entry_price"]),
                    market_price=_float(p.get("current_price")),
                    market_value=_float(p.get("market_value")),
                )
            )
        return out

    def get_clock(self) -> MarketClock:
        c = self.http.get("/v2/clock")
        ts = parse_ts(c.get("timestamp"))
        return MarketClock(
            ts=ts or self.clock.now(),
            is_open=bool(c.get("is_open")),
            next_open=parse_ts(c.get("next_open")),
            next_close=parse_ts(c.get("next_close")),
        )

    def get_order(self, client_order_id: str) -> BrokerOrder | None:
        o = self.http.get_optional(
            "/v2/orders:by_client_order_id", {"client_order_id": client_order_id}
        )
        return parse_order(o) if o else None

    def list_orders(
        self,
        *,
        status: Literal["open", "closed", "all"] = "open",
        after: datetime | None = None,
        limit: int = 500,
    ) -> list[BrokerOrder]:
        """Orders oldest first, legs nested under their parent."""
        out: list[BrokerOrder] = []
        seen: set[str] = set()
        cursor = after
        for _ in range(MAX_ORDER_PAGES):
            params: dict[str, Any] = {
                "status": status,
                "limit": min(500, limit),
                "direction": "asc",
                "nested": "true",
            }
            if cursor is not None:
                params["after"] = _iso(cursor)
            page = [parse_order(o) for o in self.http.get("/v2/orders", params) or []]
            fresh = [o for o in page if o.broker_order_id not in seen]
            for o in fresh:
                seen.add(o.broker_order_id)
            out.extend(fresh)
            if len(page) < params["limit"] or not fresh:
                break
            stamps = [o.submitted_at for o in page if o.submitted_at is not None]
            if not stamps:
                break
            cursor = max(stamps)
        return out

    # -- writes ----------------------------------------------------------------------

    def cancel_order(self, broker_order_id: str) -> None:
        self.http.delete(f"/v2/orders/{broker_order_id}")

    def liquidate_paper_account(self) -> None:
        """Cancel every open order, then close every position at market. Paper
        endpoint only; callers must hold an explicit human approval."""
        if not self.paper or self.base_url != PAPER_URL:
            raise BrokerError(
                self.name, "Account liquidation is available only for paper accounts."
            )
        self.http.delete("/v2/orders")
        self.http.delete("/v2/positions?cancel_orders=true")

    def _ack(self, order: BrokerOrder, existing: bool) -> OrderAck:
        return OrderAck(
            client_order_id=order.client_order_id,
            broker_order_id=order.broker_order_id,
            status=order.status.value,
            submitted_at=order.submitted_at or self.clock.now(),
            order=order,
            existing=existing,
        )

    def _lookup(self, client_order_id: str) -> BrokerOrder | None:
        try:
            return self.get_order(client_order_id)
        except (BrokerUnavailableError, BrokerError) as exc:
            if isinstance(exc, BrokerAuthError):
                raise
            raise OrderStateUnknownError(
                self.name,
                f"order {client_order_id} may have been received; the lookup failed: {exc}",
            ) from None

    def submit_order(self, request: OrderRequest) -> OrderAck:
        body = order_body(request)
        last_error = ""
        for attempt in range(MAX_SUBMIT_ATTEMPTS):
            result = self.http.post_once("/v2/orders", body)
            status = result.status_code
            if status in (200, 201) and isinstance(result.body, dict):
                return self._ack(parse_order(result.body), existing=False)
            if result.ambiguous:
                # It may have been placed. Never send again before looking.
                last_error = result.error or "ambiguous failure"
                found = self._lookup(request.client_order_id)
                if found is not None:
                    log.warning(
                        "order found after an ambiguous submission",
                        extra={"client_order_id": request.client_order_id, "error": last_error},
                    )
                    return self._ack(found, existing=True)
                self.http.sleep(self.http.backoff(attempt))
                continue
            if status is None or status == 429:
                # Not sent (connection refused) or rate limited before processing.
                last_error = result.error or "HTTP 429"
                self.http.sleep(self.http.backoff(attempt))
                continue
            message = result.message()
            if status == 422 and "client_order_id" in message.lower():
                found = self._lookup(request.client_order_id)
                if found is not None:
                    return self._ack(found, existing=True)
            if status == 401:
                raise BrokerAuthError(self.name, "HTTP 401 on /v2/orders", status_code=401)
            if status is not None and 400 <= status < 500:
                # 403 here is Alpaca's answer for e.g. insufficient buying power or a
                # pattern-day-trading block: a refusal, not a credentials problem.
                raise BrokerRejectedError(
                    self.name, f"order refused (HTTP {status}): {message}", status_code=status
                )
            raise BrokerError(self.name, f"unexpected HTTP {status} on /v2/orders")
        # Every attempt failed without a definite answer. A lookup that found
        # nothing just after a timeout may only mean the broker had not stored it
        # yet, so this is "unknown", not "not placed".
        raise OrderStateUnknownError(
            self.name,
            f"order {request.client_order_id}: no definite answer after "
            f"{MAX_SUBMIT_ATTEMPTS} attempts ({last_error})",
        )
