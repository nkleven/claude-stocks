"""Reconciliation: compare the broker's account, orders and positions with the
order journal and the trades ledger, record what changed, and report anything
that does not match. Discrepancies are reported, never "fixed" by trading.

Each run:

1. asks the broker for the account, positions and orders (open ones, and
   everything since the oldest unsettled journal entry), then looks up any
   unsettled journal order it did not see by its client order id;
2. updates the journal from the broker (status, fills, bracket legs). An order
   whose submission had no definite answer (``pending_submit`` after a crash,
   or ``unknown``) and that the broker still does not have after
   ``execution.unknown_order_grace_seconds`` becomes ``not_submitted``; it is
   never re-sent;
3. opens a trade for every filled entry and closes trades whose exits (legs or
   exit orders) have filled;
4. compares positions with open trades: quantity mismatches, positions this
   system did not open, positions that disappeared, fractional positions, and
   long positions without a working stop are reported;
5. records an account snapshot with the risk service, which halts trading if a
   loss limit is reached.

If the broker cannot be reached, the run is stored as ``failed`` and nothing
else happens: no snapshot, no trades, and the trading cycle that asked for it
places no orders.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select

from backend.brokerages.base import Broker, BrokerAccount, BrokerOrder, BrokerPosition
from backend.core.clock import Clock
from backend.core.config import LoadedTradingConfig
from backend.core.enums import OrderLeg, OrderStatus
from backend.core.errors import TradingSystemError
from backend.core.events import EventKind, EventSink, Severity, safe_emit
from backend.core.logging import get_logger, redact
from backend.core.provenance import account_fingerprint
from backend.database.models import Order, PaperRun, Trade
from backend.database.repositories.paper_runs import active_run_id
from backend.database.repositories.system import AuditRepository
from backend.database.repositories.trading import (
    OrderRepository,
    ReconciliationRepository,
    TradeRepository,
)
from backend.database.session import Database
from backend.execution.journal import OrderJournal
from backend.risk.service import RiskService, SnapshotResult, json_safe

log = get_logger(__name__)

LOOKBACK = timedelta(days=1)
EXIT_LEGS = (OrderLeg.STOP_LOSS.value, OrderLeg.TAKE_PROFIT.value, OrderLeg.EXIT.value)


@dataclass
class ReconcileResult:
    id: int
    status: str
    started_at: datetime
    account: BrokerAccount | None = None
    positions: list[BrokerPosition] = field(default_factory=list)
    orders_checked: int = 0
    orders_updated: int = 0
    trades_opened: int = 0
    trades_closed: int = 0
    discrepancies: list[dict[str, Any]] = field(default_factory=list)
    snapshot: SnapshotResult | None = None
    error: str | None = None
    events: list[tuple[EventKind, str, str, dict[str, Any]]] = field(default_factory=list)

    @property
    def run_id(self) -> int:
        return self.id

    @property
    def ok(self) -> bool:
        return self.status != "failed"

    def summary(self) -> dict[str, Any]:
        return json_safe(
            {
                "reconciliation_id": self.id,
                "status": self.status,
                "equity": self.account.equity if self.account else None,
                "positions": len(self.positions),
                "orders_checked": self.orders_checked,
                "orders_updated": self.orders_updated,
                "trades_opened": self.trades_opened,
                "trades_closed": self.trades_closed,
                "discrepancies": self.discrepancies,
                "halt_triggered": self.snapshot.halt_triggered if self.snapshot else None,
                "error": self.error,
            }
        )


def discrepancy(kind: str, severity: str, symbol: str | None, message: str, **details: Any):
    return {
        "kind": kind,
        "severity": severity,
        "symbol": symbol,
        "message": message,
        "details": json_safe(details),
    }


def mask_account_id(account_id: str | None) -> str | None:
    """Only the last four characters of a brokerage account number are shown or stored."""
    if not account_id:
        return account_id
    return ("*" * 4 + account_id[-4:]) if len(account_id) > 4 else "****"


def account_dict(a: BrokerAccount) -> dict[str, Any]:
    return json_safe(
        {
            "account_id": mask_account_id(a.account_id),
            "status": a.status,
            "currency": a.currency,
            "equity": a.equity,
            "cash": a.cash,
            "buying_power": a.buying_power,
            "long_market_value": a.long_market_value,
            "short_market_value": a.short_market_value,
            "pattern_day_trader": a.pattern_day_trader,
            "daytrade_count": a.daytrade_count,
            "trading_blocked": a.trading_blocked,
            "account_blocked": a.account_blocked,
            "as_of": a.as_of,
        }
    )


def position_dict(p: BrokerPosition) -> dict[str, Any]:
    return json_safe(
        {
            "symbol": p.symbol,
            "qty": p.qty,
            "avg_entry_price": p.avg_entry_price,
            "market_price": p.market_price,
            "market_value": p.market_value,
        }
    )


class Reconciler:
    def __init__(
        self,
        *,
        db: Database,
        trading: LoadedTradingConfig,
        clock: Clock,
        broker: Broker,
        journal: OrderJournal,
        risk: RiskService,
        events: EventSink | None = None,
        guard: Callable[[], None] = lambda: None,
    ):
        self.events = events
        self.guard = guard
        self.db = db
        self.config = trading.config
        self.clock = clock
        self.broker = broker
        self.journal = journal
        self.risk = risk
        self.mode = journal.mode
        self._pending: list[tuple[EventKind, str, str, dict[str, Any]]] = []

    # -- entry point -------------------------------------------------------------------

    def run(self, triggered_by: str = "system") -> ReconcileResult:
        self.guard()
        started = self.clock.now()
        self._pending = []  # events of trades closed in this run (sent after commit)
        try:
            process = getattr(self.broker, "process", None)
            if callable(process):  # the simulated broker triggers its open legs here
                process()
            account = self.broker.get_account()
            if self.mode == "paper":
                with self.db.session() as s:
                    run_id = active_run_id(s, self.mode, self.broker.name)
                    run = s.get(PaperRun, run_id) if run_id is not None else None
                    expected = run.account_fingerprint if run is not None else None
                if expected and expected != account_fingerprint(
                    self.broker.name, account.account_id
                ):
                    return self._failed(
                        started,
                        triggered_by,
                        "The paper account identity changed. Reconnect it in Setup before "
                        "reconciling or placing orders; its balances were not recorded.",
                    )
            positions = self.broker.get_positions()
            seen = self._fetch_orders(started)
        except (TradingSystemError, OSError, ValueError, KeyError) as exc:
            return self._failed(started, triggered_by, f"{type(exc).__name__}: {exc}")
        if not account.valid():
            return self._failed(started, triggered_by, "broker returned invalid account values")
        self.guard()

        result = ReconcileResult(
            id=0, status="ok", started_at=started, account=account, positions=positions
        )
        now = self.clock.now()
        with self.db.session() as s:
            self._update_orders(s, seen, now, result)
            self._update_trades(s, now, result)
            self._compare_positions(s, positions, now, result)
        try:
            self.guard()
            result.snapshot = self.risk.record_account_snapshot(
                equity=account.equity,
                cash=account.cash,
                buying_power=max(0.0, account.buying_power),
                source=f"broker:{self.broker.name}",
                gross_exposure=account.gross_exposure,
                positions=len(positions),
                ts=now,
                actor=triggered_by,
            )
        except ValueError as exc:
            result.discrepancies.append(discrepancy("snapshot_refused", "critical", None, str(exc)))
        if result.discrepancies:
            result.status = "discrepancies"
        self._store(result, triggered_by)
        self._notify(result)
        for d in result.discrepancies:
            if d["severity"] != "info":
                log.warning(
                    "reconciliation discrepancy",
                    extra={"kind": d["kind"], "symbol": d["symbol"], "detail": d["message"]},
                )
        return result

    # -- broker reads ------------------------------------------------------------------

    def _fetch_orders(self, now: datetime) -> dict[str, BrokerOrder]:
        """Broker orders by client order id: open ones, everything since the oldest
        unsettled journal entry, and direct lookups for anything still missing."""
        with self.db.session() as s:
            repo = OrderRepository(s)
            earliest = repo.earliest_open_created(self.mode)
            wanted = [
                (r.client_order_id, r.broker_order_id)
                for r in repo.open(self.mode)
                if r.leg in (OrderLeg.ENTRY.value, OrderLeg.EXIT.value) or r.broker_order_id
            ]
        after = min(earliest or now, now - LOOKBACK) - timedelta(hours=1)
        tops = self.broker.list_orders(status="open") + self.broker.list_orders(
            status="all", after=after
        )
        seen: dict[str, BrokerOrder] = {}
        for top in tops:
            for o in top.walk():
                seen[o.client_order_id] = o
        by_broker_id = {o.broker_order_id: o for o in seen.values()}
        for client_id, broker_id in wanted:
            if client_id in seen or (broker_id and broker_id in by_broker_id):
                continue
            found = self.broker.get_order(client_id)
            if found is not None:
                for o in found.walk():
                    seen[o.client_order_id] = o
        return seen

    # -- journal -----------------------------------------------------------------------

    def _update_orders(
        self, s: Any, seen: dict[str, BrokerOrder], now: datetime, result: ReconcileResult
    ) -> None:
        repo = OrderRepository(s)
        by_broker_id = {o.broker_order_id: o for o in seen.values()}
        grace = timedelta(seconds=self.config.execution.unknown_order_grace_seconds)
        open_rows = repo.open(self.mode)
        result.orders_checked = len(open_rows)
        for row in open_rows:
            bo = seen.get(row.client_order_id) or (
                by_broker_id.get(row.broker_order_id) if row.broker_order_id else None
            )
            if bo is not None:
                if row.parent_id is None and row.broker_order_id is None:
                    row.submitted_at = row.submitted_at or bo.submitted_at
                    AuditRepository(s).record(
                        "system",
                        "order.found_at_broker",
                        now,
                        "order",
                        row.id,
                        {"client_order_id": row.client_order_id, "was": row.status},
                    )
                if self.journal.apply(s, row, bo, now):
                    result.orders_updated += 1
                    if row.status == OrderStatus.PARTIALLY_FILLED.value:
                        result.events.append(
                            (
                                EventKind.PARTIAL_FILL,
                                f"Partial fill: {row.filled_qty}/{row.qty} {row.symbol}",
                                f"{row.side} {row.symbol} ({row.leg}) filled {row.filled_qty} of "
                                f"{row.qty} so far ({self.mode}).",
                                {
                                    "order_id": row.id,
                                    "dedup_key": f"partial:{row.id}:{row.filled_qty}",
                                },
                            )
                        )
                continue
            if row.status in (OrderStatus.PENDING_SUBMIT.value, OrderStatus.UNKNOWN.value):
                if now - row.created_at >= grace:
                    row.status = OrderStatus.NOT_SUBMITTED.value
                    row.error = (
                        row.error + "; " if row.error else ""
                    ) + "the broker has no order with this client order id"
                    row.closed_at = now
                    row.updated_at = now
                    result.orders_updated += 1
                    AuditRepository(s).record(
                        "system",
                        "order.not_submitted",
                        now,
                        "order",
                        row.id,
                        {"client_order_id": row.client_order_id, "symbol": row.symbol},
                    )
                continue
            result.discrepancies.append(
                discrepancy(
                    "order_missing_at_broker",
                    "warning",
                    row.symbol,
                    f"order {row.client_order_id} ({row.status}) is not known to the broker",
                    order_id=row.id,
                )
            )
        # Orders at the broker that this system did not place.
        known = set(
            s.scalars(select(Order.client_order_id).where(Order.client_order_id.in_(list(seen))))
        )
        known_ids = set(
            s.scalars(
                select(Order.broker_order_id).where(Order.broker_order_id.in_(list(by_broker_id)))
            )
        )
        for o in seen.values():
            if o.client_order_id in known or o.broker_order_id in known_ids or o.is_final:
                continue
            result.discrepancies.append(
                discrepancy(
                    "unknown_broker_order",
                    "warning",
                    o.symbol,
                    f"open order {o.broker_order_id} at the broker was not placed by this system",
                    client_order_id=o.client_order_id,
                    side=o.side.value,
                    qty=o.qty,
                )
            )

    # -- trades ------------------------------------------------------------------------

    def _update_trades(self, s: Any, now: datetime, result: ReconcileResult) -> None:
        orders = OrderRepository(s)
        trades = TradeRepository(s)
        untracked = s.scalars(
            select(Order)
            .where(
                Order.mode == self.mode,
                Order.leg == OrderLeg.ENTRY.value,
                Order.filled_qty > 0,
                Order.trade_id.is_(None),
            )
            .order_by(Order.id)
        ).all()
        for entry in untracked:
            trade = trades.add(
                mode=self.mode,
                paper_run_id=entry.paper_run_id,
                symbol=entry.symbol,
                strategy=entry.strategy,
                direction="long" if entry.side == "buy" else "short",
                status="open",
                entry_order_id=entry.id,
                qty=entry.filled_qty,
                entry_price=float(entry.filled_avg_price or 0.0),
                entry_at=entry.filled_at or now,
                stop_price=entry.stop_price,
                target_price=entry.limit_price,
                exit_qty=0,
                updated_at=now,
            )
            entry.trade_id = trade.id
            for leg in orders.children(entry.id):
                leg.trade_id = trade.id
            result.trades_opened += 1
            verb = "Bought" if trade.direction == "long" else "Sold short"
            result.events.append(
                (
                    EventKind.ORDER_EXECUTED,
                    f"{verb} {trade.qty} {trade.symbol} at {trade.entry_price:,.2f}",
                    f"{verb} {trade.qty} {trade.symbol} at {trade.entry_price:,.2f} "
                    f"({self.mode}, strategy {trade.strategy or '-'}).\n"
                    f"Protective stop: {trade.stop_price}  target: {trade.target_price}",
                    {"trade_id": trade.id, "dedup_key": f"trade-open:{trade.id}"},
                )
            )
            AuditRepository(s).record(
                "system",
                "trade.opened",
                now,
                "trade",
                trade.id,
                {"symbol": trade.symbol, "qty": trade.qty, "entry_price": trade.entry_price},
            )
        for trade in trades.open(self.mode):
            entry = orders.get(trade.entry_order_id)
            if entry is not None and entry.filled_qty > trade.qty:
                trade.qty = entry.filled_qty
                trade.entry_price = float(entry.filled_avg_price or trade.entry_price)
                trade.updated_at = now
            fills = [
                o for o in orders.for_trade(trade.id) if o.leg in EXIT_LEGS and o.filled_qty > 0
            ]
            qty = sum(o.filled_qty for o in fills)
            if qty == trade.exit_qty:
                continue
            trade.exit_qty = min(qty, trade.qty)
            trade.exit_price = (
                sum(o.filled_qty * float(o.filled_avg_price or 0.0) for o in fills) / qty
            )
            trade.updated_at = now
            entry_done = entry is None or OrderStatus(entry.status).is_final
            if trade.exit_qty >= trade.qty and entry_done:
                last = max(fills, key=lambda o: (o.filled_at or now, o.id))
                reason = (
                    (last.details or {}).get("exit_reason", last.leg)
                    if last.leg == OrderLeg.EXIT.value
                    else last.leg
                )
                self._close(s, trade, reason, last.filled_at or now, now)
                result.trades_closed += 1

    def _close(self, s: Any, trade: Trade, reason: str, exit_at: datetime, now: datetime) -> None:
        trade.status = "closed"
        trade.exit_reason = reason
        trade.exit_at = exit_at
        trade.closed_at = exit_at
        trade.updated_at = now
        if trade.exit_price is not None:
            sign = 1.0 if trade.direction == "long" else -1.0
            trade.realized_pnl = sign * (trade.exit_price - trade.entry_price) * trade.qty
        kind = {
            OrderLeg.STOP_LOSS.value: EventKind.STOP_LOSS_HIT,
            OrderLeg.TAKE_PROFIT.value: EventKind.TARGET_HIT,
            OrderLeg.EXIT.value: EventKind.ORDER_EXECUTED,
        }.get(reason, EventKind.RECONCILIATION)
        label = {
            EventKind.STOP_LOSS_HIT: "Stop-loss hit",
            EventKind.TARGET_HIT: "Target reached",
            EventKind.ORDER_EXECUTED: "Position closed",
        }.get(kind, "Position closed without a visible fill")
        pnl = (
            f"realized P&L {trade.realized_pnl:+,.2f}"
            if trade.realized_pnl is not None
            else "no exit price known; P&L not recorded"
        )
        price = f"{trade.exit_price:,.2f}" if trade.exit_price is not None else "unknown"
        self._pending.append(
            (
                kind,
                f"{label}: {trade.symbol} ({pnl})",
                f"{label}: {trade.qty} {trade.symbol} entered at {trade.entry_price:,.2f}, "
                f"exited at {price} ({self.mode}, strategy {trade.strategy or '-'}); {pnl}.",
                {"trade_id": trade.id, "reason": reason, "dedup_key": f"trade-close:{trade.id}"},
            )
        )
        AuditRepository(s).record(
            "system",
            "trade.closed",
            now,
            "trade",
            trade.id,
            {
                "symbol": trade.symbol,
                "reason": reason,
                "exit_price": trade.exit_price,
                "realized_pnl": trade.realized_pnl,
            },
        )

    # -- positions ---------------------------------------------------------------------

    def _compare_positions(
        self,
        s: Any,
        positions: list[BrokerPosition],
        now: datetime,
        result: ReconcileResult,
    ) -> None:
        orders = OrderRepository(s)
        trades = TradeRepository(s)
        expected: dict[str, int] = defaultdict(int)
        by_symbol: dict[str, list[Trade]] = defaultdict(list)
        for t in trades.open(self.mode):
            sign = 1 if t.direction == "long" else -1
            expected[t.symbol] += sign * (t.qty - t.exit_qty)
            by_symbol[t.symbol].append(t)
        held = {p.symbol: p for p in positions}
        stops: dict[str, int] = defaultdict(int)
        for o in orders.open(self.mode, legs=(OrderLeg.STOP_LOSS.value,)):
            stops[o.symbol] += o.qty - o.filled_qty
        for symbol in sorted(set(expected) | set(held)):
            p = held.get(symbol)
            qty = p.qty if p is not None else 0.0
            want = expected.get(symbol, 0)
            if p is not None and p.whole_qty is None:
                result.discrepancies.append(
                    discrepancy(
                        "fractional_position",
                        "warning",
                        symbol,
                        f"the broker holds a fractional position of {qty:g}",
                        broker_qty=qty,
                    )
                )
            if abs(qty - want) > 1e-9:
                if want == 0:
                    kind, msg = "untracked_position", "a position this system did not open"
                elif qty == 0:
                    kind, msg = (
                        "missing_position",
                        f"expected {want} shares from open trades; the broker holds none",
                    )
                else:
                    kind, msg = (
                        "position_mismatch",
                        f"expected {want} shares from open trades; the broker holds {qty:g}",
                    )
                result.discrepancies.append(
                    discrepancy(kind, "warning", symbol, msg, broker_qty=qty, expected_qty=want)
                )
                if kind == "missing_position":
                    self._close_vanished(s, by_symbol[symbol], now, result)
            if qty > 0 and stops.get(symbol, 0) < qty:
                result.discrepancies.append(
                    discrepancy(
                        "unprotected_position",
                        "critical",
                        symbol,
                        f"long {qty:g} shares with working stops for only {stops.get(symbol, 0)}",
                        broker_qty=qty,
                        stop_qty=stops.get(symbol, 0),
                    )
                )

    def _close_vanished(
        self, s: Any, open_trades: list[Trade], now: datetime, result: ReconcileResult
    ) -> None:
        """The broker holds nothing but trades are open. If every order of those
        trades is settled, the position was closed in a way this system did not see
        a fill for: close the trades without a price (no P&L is invented)."""
        orders = OrderRepository(s)
        for t in open_trades:
            related = orders.for_trade(t.id)
            if any(not OrderStatus(o.status).is_final for o in related):
                continue
            t.exit_price = None
            self._close(s, t, "reconciled", now, now)
            result.trades_closed += 1

    # -- storage -----------------------------------------------------------------------

    def _store(self, result: ReconcileResult, triggered_by: str) -> None:
        with self.db.session() as s:
            row = ReconciliationRepository(s).add(
                mode=self.mode,
                broker=self.broker.name,
                paper_run_id=active_run_id(s, self.mode, self.broker.name),
                status=result.status,
                account=account_dict(result.account) if result.account else {},
                positions=[position_dict(p) for p in result.positions],
                orders_checked=result.orders_checked,
                orders_updated=result.orders_updated,
                discrepancies=result.discrepancies,
                snapshot_id=result.snapshot.snapshot_id if result.snapshot else None,
                halt_triggered=(
                    result.snapshot.halt_triggered.value
                    if result.snapshot and result.snapshot.halt_triggered
                    else None
                ),
                error=result.error,
                triggered_by=triggered_by,
                started_at=result.started_at,
                finished_at=self.clock.now(),
            )
            result.id = row.id

    def _failed(self, started: datetime, triggered_by: str, error: str) -> ReconcileResult:
        self.guard()
        text = redact(error)[:1000]
        log.error("reconciliation failed", extra={"error": text})
        result = ReconcileResult(id=0, status="failed", started_at=started, error=text)
        self._store(result, triggered_by)
        safe_emit(
            self.events,
            EventKind.BROKER_FAILURE,
            f"Broker unreachable or invalid ({self.broker.name})",
            f"Reconciliation #{result.id} could not read the {self.broker.name} account: "
            f"{text}\n\nNo new orders are placed until a reconciliation succeeds. "
            "Broker-side stop-loss orders already placed stay active at the broker.",
            details={"reconciliation_id": result.id},
            dedup_key=f"broker-failure:{self.mode}:{self.broker.name}",
        )
        return result

    def _notify(self, result: ReconcileResult) -> None:
        for kind, title, body, extra in [*result.events, *self._pending]:
            details = {k: v for k, v in extra.items() if k != "dedup_key"}
            safe_emit(
                self.events, kind, title, body, details=details, dedup_key=extra.get("dedup_key")
            )
        self._pending = []
        problems = [d for d in result.discrepancies if d["severity"] != "info"]
        if problems:
            critical = any(d["severity"] == "critical" for d in problems)
            lines = [f"- {d['kind']} {d['symbol'] or ''}: {d['message']}" for d in problems]
            key = ",".join(sorted(f"{d['kind']}:{d['symbol']}" for d in problems))
            safe_emit(
                self.events,
                EventKind.RECONCILIATION,
                f"Reconciliation found {len(problems)} discrepanc"
                + ("y" if len(problems) == 1 else "ies"),
                f"Reconciliation #{result.id} ({self.broker.name}, {self.mode}):\n"
                + "\n".join(lines)
                + "\n\nNew entries in the affected symbols are blocked until a "
                "reconciliation is clean.",
                severity=Severity.CRITICAL if critical else Severity.WARNING,
                details={"reconciliation_id": result.id, "discrepancies": problems},
                dedup_key=f"discrepancies:{self.mode}:{key}"[:200],
            )
