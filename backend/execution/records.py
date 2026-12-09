"""Read-only views of the trading records (orders, trades, reconciliations,
worker runs) for the API and the CLI. They work without a broker configured:
everything here comes from the database, never from the broker."""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime
from typing import Any

from sqlalchemy import select

from backend.core.provenance import json_document as json_safe
from backend.database.models import AccountSnapshot, Order, Reconciliation, Trade, WorkerRun
from backend.database.repositories.paper_runs import resolve_scope
from backend.database.repositories.trading import (
    OrderRepository,
    ReconciliationRepository,
    TradeRepository,
    WorkerRunRepository,
)
from backend.database.session import Database

MAX_LIMIT = 500


def _limit(limit: int, offset: int) -> tuple[int, int]:
    if not 1 <= limit <= MAX_LIMIT:
        raise ValueError(f"limit must be between 1 and {MAX_LIMIT}")
    if offset < 0:
        raise ValueError("offset cannot be negative")
    return limit, offset


def order_dict(row: Order) -> dict[str, Any]:
    return json_safe(
        {
            "id": row.id,
            "mode": row.mode,
            "broker": row.broker,
            "paper_run_id": row.paper_run_id,
            "client_order_id": row.client_order_id,
            "broker_order_id": row.broker_order_id,
            "parent_id": row.parent_id,
            "leg": row.leg,
            "decision_id": row.decision_id,
            "signal_id": row.signal_id,
            "signal_ref": row.signal_ref,
            "watchlist_id": row.watchlist_id,
            "scanner_candidate_id": row.scanner_candidate_id,
            "trade_id": row.trade_id,
            "strategy": row.strategy,
            "symbol": row.symbol,
            "side": row.side,
            "intent": row.intent,
            "qty": row.qty,
            "order_type": row.order_type,
            "order_class": row.order_class,
            "time_in_force": row.time_in_force,
            "stop_price": row.stop_price,
            "limit_price": row.limit_price,
            "status": row.status,
            "broker_status": row.broker_status,
            "filled_qty": row.filled_qty,
            "filled_avg_price": row.filled_avg_price,
            "error": row.error,
            "details": row.details or {},
            "created_at": row.created_at,
            "submitted_at": row.submitted_at,
            "updated_at": row.updated_at,
        }
    )


def trade_dict(row: Trade) -> dict[str, Any]:
    return json_safe(
        {
            "id": row.id,
            "mode": row.mode,
            "symbol": row.symbol,
            "paper_run_id": row.paper_run_id,
            "strategy": row.strategy,
            "direction": row.direction,
            "status": row.status,
            "entry_order_id": row.entry_order_id,
            "qty": row.qty,
            "entry_price": row.entry_price,
            "entry_at": row.entry_at,
            "stop_price": row.stop_price,
            "target_price": row.target_price,
            "exit_qty": row.exit_qty,
            "exit_price": row.exit_price,
            "exit_at": row.exit_at,
            "exit_reason": row.exit_reason,
            "realized_pnl": row.realized_pnl,
            "closed_at": row.closed_at,
            "updated_at": row.updated_at,
        }
    )


def reconciliation_dict(row: Reconciliation, *, full: bool = True) -> dict[str, Any]:
    out: dict[str, Any] = {
        "id": row.id,
        "mode": row.mode,
        "broker": row.broker,
        "paper_run_id": row.paper_run_id,
        "status": row.status,
        "equity": (row.account or {}).get("equity"),
        "positions_count": len(row.positions or []),
        "orders_checked": row.orders_checked,
        "orders_updated": row.orders_updated,
        "discrepancy_count": len(row.discrepancies or []),
        "halt_triggered": row.halt_triggered,
        "error": row.error,
        "triggered_by": row.triggered_by,
        "started_at": row.started_at,
        "finished_at": row.finished_at,
    }
    if full:
        out.update(
            account=row.account or {},
            positions=row.positions or [],
            discrepancies=row.discrepancies or [],
            snapshot_id=row.snapshot_id,
        )
    return json_safe(out)


def worker_run_dict(row: WorkerRun) -> dict[str, Any]:
    return json_safe(
        {
            "id": row.id,
            "mode": row.mode,
            "config_sha256": row.config_sha256,
            "broker": row.broker,
            "paper_run_id": row.paper_run_id,
            "kind": row.kind,
            "slot": row.slot,
            "status": row.status,
            "summary": row.summary or {},
            "error": row.error,
            "triggered_by": row.triggered_by,
            "started_at": row.started_at,
            "finished_at": row.finished_at,
        }
    )


class TradingRecords:
    def __init__(self, db: Database, mode: str, *, broker: str | None = None):
        self.db = db
        self.mode = mode
        self.broker = broker

    def _scope(self, s, run_id: int | None = None):
        return resolve_scope(s, self.broker, run_id) if self.mode == "paper" else None

    def orders(
        self,
        *,
        symbol: str | None = None,
        status: str | None = None,
        leg: str | None = None,
        limit: int = 50,
        offset: int = 0,
        run_id: int | None = None,
    ) -> list[dict[str, Any]]:
        limit, offset = _limit(limit, offset)
        with self.db.session() as s:
            rows = OrderRepository(s).list(
                mode=self.mode,
                symbol=symbol.upper() if symbol else None,
                status=status,
                leg=leg,
                limit=limit,
                offset=offset,
                scope=self._scope(s, run_id),
            )
            return [order_dict(r) for r in rows]

    def order(self, order_id: int) -> dict[str, Any] | None:
        with self.db.session() as s:
            repo = OrderRepository(s)
            row = repo.get(order_id)
            if row is None or row.mode != self.mode:
                return None
            return {**order_dict(row), "legs": [order_dict(c) for c in repo.children(row.id)]}

    def trades(
        self,
        *,
        symbol: str | None = None,
        status: str | None = None,
        strategy: str | None = None,
        limit: int = 50,
        offset: int = 0,
        run_id: int | None = None,
    ) -> list[dict[str, Any]]:
        limit, offset = _limit(limit, offset)
        with self.db.session() as s:
            rows = TradeRepository(s).list(
                mode=self.mode,
                symbol=symbol.upper() if symbol else None,
                status=status,
                strategy=strategy,
                limit=limit,
                offset=offset,
                scope=self._scope(s, run_id),
            )
            return [trade_dict(r) for r in rows]

    def trade(self, trade_id: int) -> dict[str, Any] | None:
        with self.db.session() as s:
            row = TradeRepository(s).get(trade_id)
            if row is None or row.mode != self.mode:
                return None
            orders = OrderRepository(s).for_trade(row.id)
            return {**trade_dict(row), "orders": [order_dict(o) for o in orders]}

    def reconciliations(self, *, limit: int = 50, offset: int = 0) -> list[dict[str, Any]]:
        limit, offset = _limit(limit, offset)
        with self.db.session() as s:
            rows = ReconciliationRepository(s).list(mode=self.mode, limit=limit, offset=offset)
            return [reconciliation_dict(r, full=False) for r in rows]

    def reconciliation(self, rec_id: int) -> dict[str, Any] | None:
        with self.db.session() as s:
            row = ReconciliationRepository(s).get(rec_id)
            if row is None or row.mode != self.mode:
                return None
            return reconciliation_dict(row)

    def worker_runs(
        self, *, kind: str | None = None, limit: int = 50, offset: int = 0
    ) -> list[dict[str, Any]]:
        limit, offset = _limit(limit, offset)
        with self.db.session() as s:
            rows = WorkerRunRepository(s).list(
                mode=self.mode, kind=kind, limit=limit, offset=offset
            )
            return [worker_run_dict(r) for r in rows]

    def performance(self, *, run_id: int | None = None) -> dict[str, Any]:
        """Realized results per strategy from the trades ledger. Win rates and
        averages come with their sample size: a handful of trades says little."""
        with self.db.session() as s:
            scope = self._scope(s, run_id)
            q = (
                select(Trade)
                .join(Order, Order.id == Trade.entry_order_id)
                .where(
                    Trade.mode == self.mode,
                )
            )
            if scope is not None:
                q = q.where(scope.clause(Trade.paper_run_id))
                if scope.broker is not None:
                    q = q.where(Order.broker == scope.broker)
            rows = list(s.scalars(q))
        by: dict[str, dict[str, Any]] = defaultdict(
            lambda: {
                "trades": 0,
                "open": 0,
                "closed": 0,
                "closed_with_price": 0,
                "winners": 0,
                "losers": 0,
                "realized_pnl": 0.0,
                "exit_reasons": defaultdict(int),
            }
        )
        for t in rows:
            b = by[t.strategy or "(none)"]
            b["trades"] += 1
            if t.status == "open":
                b["open"] += 1
                continue
            b["closed"] += 1
            b["exit_reasons"][t.exit_reason or "unknown"] += 1
            if t.realized_pnl is not None:
                b["closed_with_price"] += 1
                b["realized_pnl"] += t.realized_pnl
                b["winners"] += t.realized_pnl > 0
                b["losers"] += t.realized_pnl < 0
        out = []
        for name, b in sorted(by.items()):
            n = b["closed_with_price"]
            out.append(
                {
                    "strategy": name,
                    **{k: v for k, v in b.items() if k != "exit_reasons"},
                    "exit_reasons": dict(b["exit_reasons"]),
                    "win_rate": b["winners"] / n if n else None,
                    "avg_pnl": b["realized_pnl"] / n if n else None,
                }
            )
        return json_safe(
            {
                "mode": self.mode,
                "paper_run": scope.document() if scope else None,
                "strategies": out,
                "note": (
                    "Realized results of closed trades only (paper fills are simulated). "
                    "Small samples are noise; past results do not predict future results."
                ),
            }
        )

    def equity(
        self,
        since: datetime | None = None,
        limit: int = 5000,
        *,
        run_id: int | None = None,
    ) -> list[dict[str, Any]]:
        """Broker account snapshots (one point per reconciliation), oldest first."""
        q = select(AccountSnapshot).where(
            AccountSnapshot.mode == self.mode, AccountSnapshot.source.like("broker:%")
        )
        if since is not None:
            q = q.where(AccountSnapshot.ts >= since)
        with self.db.session() as s:
            scope = self._scope(s, run_id)
            if scope is not None:
                q = q.where(scope.clause(AccountSnapshot.paper_run_id))
                if scope.broker is not None:
                    q = q.where(AccountSnapshot.source == f"broker:{scope.broker}")
            q = q.order_by(AccountSnapshot.ts.desc(), AccountSnapshot.id.desc()).limit(limit)
            rows = list(s.scalars(q))
        return json_safe(
            [
                {
                    "ts": r.ts,
                    "equity": r.equity,
                    "cash": r.cash,
                    "drawdown_pct": (
                        (r.peak_equity - r.equity) / r.peak_equity if r.peak_equity else None
                    ),
                }
                for r in reversed(rows)
            ]
        )

    def overview(self) -> dict[str, Any]:
        """Counts and the latest runs, from the database only."""
        with self.db.session() as s:
            orders = OrderRepository(s)
            open_orders = orders.open(self.mode)
            unsettled = [o for o in open_orders if o.status in ("pending_submit", "unknown")]
            latest_rec = ReconciliationRepository(s).latest(self.mode)
            runs = WorkerRunRepository(s)
            latest_cycle = runs.latest(self.mode, "trading_cycle")
            return json_safe(
                {
                    "mode": self.mode,
                    "open_orders": len(open_orders),
                    "unsettled_orders": len(unsettled),
                    "open_trades": len(TradeRepository(s).open(self.mode)),
                    "latest_reconciliation": (
                        reconciliation_dict(latest_rec, full=False) if latest_rec else None
                    ),
                    "latest_cycle": worker_run_dict(latest_cycle) if latest_cycle else None,
                }
            )
