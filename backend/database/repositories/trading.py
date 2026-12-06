"""Repositories for orders, trades, reconciliations, worker runs, daily reports and
live-trading authorizations (Phase 6)."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import date, datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from backend.core.enums import FINAL_ORDER_STATUSES
from backend.database.models import (
    AccountSnapshot,
    DailyReport,
    LiveAuthorization,
    Order,
    Reconciliation,
    Trade,
    WorkerRun,
)

FINAL = tuple(s.value for s in FINAL_ORDER_STATUSES)
TOP_LEGS = ("entry", "exit")


class OrderRepository:
    def __init__(self, session: Session):
        self.s = session

    def add(self, **fields: Any) -> Order:
        row = Order(**fields)
        self.s.add(row)
        self.s.flush()
        return row

    def get(self, order_id: int) -> Order | None:
        return self.s.get(Order, order_id)

    def lock(self, order_id: int) -> Order:
        return self.s.scalars(select(Order).where(Order.id == order_id).with_for_update()).one()

    def by_client_id(self, client_order_id: str) -> Order | None:
        return self.s.scalars(
            select(Order).where(Order.client_order_id == client_order_id)
        ).one_or_none()

    def by_broker_id(self, broker: str, broker_order_id: str) -> Order | None:
        return self.s.scalars(
            select(Order).where(Order.broker == broker, Order.broker_order_id == broker_order_id)
        ).one_or_none()

    def open(self, mode: str, *, legs: Iterable[str] | None = None) -> list[Order]:
        """Orders that are not final (could still fill or might exist at the broker)."""
        q = select(Order).where(Order.mode == mode, Order.status.not_in(FINAL))
        if legs is not None:
            q = q.where(Order.leg.in_(tuple(legs)))
        return list(self.s.scalars(q.order_by(Order.id)))

    def children(self, parent_id: int) -> list[Order]:
        return list(self.s.scalars(select(Order).where(Order.parent_id == parent_id)))

    def for_trade(self, trade_id: int) -> list[Order]:
        return list(self.s.scalars(select(Order).where(Order.trade_id == trade_id)))

    def acted_on_signal(self, mode: str, signal_ref: str) -> Order | None:
        """An order for this signal that is open or got (part of) a fill."""
        q = (
            select(Order)
            .where(Order.mode == mode, Order.signal_ref == signal_ref)
            .where((Order.status.not_in(FINAL)) | (Order.filled_qty > 0))
            .limit(1)
        )
        return self.s.scalars(q).one_or_none()

    def created_between(self, mode: str, start: datetime, end: datetime) -> list[Order]:
        q = (
            select(Order)
            .where(Order.mode == mode, Order.created_at >= start, Order.created_at < end)
            .where(Order.leg.in_(TOP_LEGS))
            .order_by(Order.id)
        )
        return list(self.s.scalars(q))

    def earliest_open_created(self, mode: str) -> datetime | None:
        return self.s.scalar(
            select(func.min(Order.created_at)).where(Order.mode == mode, Order.status.not_in(FINAL))
        )

    def list(
        self,
        *,
        mode: str | None = None,
        symbol: str | None = None,
        status: str | None = None,
        leg: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[Order]:
        q = select(Order)
        if mode is not None:
            q = q.where(Order.mode == mode)
        if symbol is not None:
            q = q.where(Order.symbol == symbol)
        if status is not None:
            q = q.where(Order.status == status)
        if leg is not None:
            q = q.where(Order.leg == leg)
        return list(self.s.scalars(q.order_by(Order.id.desc()).limit(limit).offset(offset)))


class TradeRepository:
    def __init__(self, session: Session):
        self.s = session

    def add(self, **fields: Any) -> Trade:
        row = Trade(**fields)
        self.s.add(row)
        self.s.flush()
        return row

    def get(self, trade_id: int) -> Trade | None:
        return self.s.get(Trade, trade_id)

    def by_entry(self, entry_order_id: int) -> Trade | None:
        return self.s.scalars(
            select(Trade).where(Trade.entry_order_id == entry_order_id)
        ).one_or_none()

    def open(self, mode: str, symbol: str | None = None) -> list[Trade]:
        q = select(Trade).where(Trade.mode == mode, Trade.status == "open")
        if symbol is not None:
            q = q.where(Trade.symbol == symbol)
        return list(self.s.scalars(q.order_by(Trade.id)))

    def closed_between(self, mode: str, start: datetime, end: datetime) -> list[Trade]:
        q = select(Trade).where(
            Trade.mode == mode,
            Trade.status == "closed",
            Trade.closed_at >= start,
            Trade.closed_at < end,
        )
        return list(self.s.scalars(q.order_by(Trade.closed_at)))

    def closed_with_price(self, mode: str) -> list[Trade]:
        q = select(Trade).where(
            Trade.mode == mode, Trade.status == "closed", Trade.exit_price.is_not(None)
        )
        return list(self.s.scalars(q.order_by(Trade.closed_at)))

    def list(
        self,
        *,
        mode: str | None = None,
        symbol: str | None = None,
        status: str | None = None,
        strategy: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[Trade]:
        q = select(Trade)
        if mode is not None:
            q = q.where(Trade.mode == mode)
        if symbol is not None:
            q = q.where(Trade.symbol == symbol)
        if status is not None:
            q = q.where(Trade.status == status)
        if strategy is not None:
            q = q.where(Trade.strategy == strategy)
        return list(self.s.scalars(q.order_by(Trade.id.desc()).limit(limit).offset(offset)))


class ReconciliationRepository:
    def __init__(self, session: Session):
        self.s = session

    def add(self, **fields: Any) -> Reconciliation:
        row = Reconciliation(**fields)
        self.s.add(row)
        self.s.flush()
        return row

    def get(self, rec_id: int) -> Reconciliation | None:
        return self.s.get(Reconciliation, rec_id)

    def latest(self, mode: str) -> Reconciliation | None:
        q = (
            select(Reconciliation)
            .where(Reconciliation.mode == mode)
            .order_by(Reconciliation.id.desc())
            .limit(1)
        )
        return self.s.scalars(q).one_or_none()

    def between(self, mode: str, start: datetime, end: datetime) -> list[Reconciliation]:
        q = select(Reconciliation).where(
            Reconciliation.mode == mode,
            Reconciliation.started_at >= start,
            Reconciliation.started_at < end,
        )
        return list(self.s.scalars(q.order_by(Reconciliation.id)))

    def list(self, *, mode: str | None = None, limit: int = 50, offset: int = 0):
        q = select(Reconciliation)
        if mode is not None:
            q = q.where(Reconciliation.mode == mode)
        q = q.order_by(Reconciliation.id.desc()).limit(limit).offset(offset)
        return list(self.s.scalars(q))


class WorkerRunRepository:
    def __init__(self, session: Session):
        self.s = session

    def start(self, **fields: Any) -> WorkerRun:
        row = WorkerRun(status="running", **fields)
        self.s.add(row)
        self.s.flush()
        return row

    def get(self, run_id: int) -> WorkerRun | None:
        return self.s.get(WorkerRun, run_id)

    def done(self, mode: str, kind: str, slot: datetime) -> WorkerRun | None:
        """A run of ``kind`` for ``slot`` that completed (succeeded or partial)."""
        q = (
            select(WorkerRun)
            .where(
                WorkerRun.mode == mode,
                WorkerRun.kind == kind,
                WorkerRun.slot == slot,
                WorkerRun.status.in_(("succeeded", "partial")),
            )
            .limit(1)
        )
        return self.s.scalars(q).one_or_none()

    def latest(self, mode: str, kind: str) -> WorkerRun | None:
        q = (
            select(WorkerRun)
            .where(WorkerRun.mode == mode, WorkerRun.kind == kind)
            .order_by(WorkerRun.id.desc())
            .limit(1)
        )
        return self.s.scalars(q).one_or_none()

    def list(
        self, *, mode: str | None = None, kind: str | None = None, limit: int = 50, offset: int = 0
    ) -> list[WorkerRun]:
        q = select(WorkerRun)
        if mode is not None:
            q = q.where(WorkerRun.mode == mode)
        if kind is not None:
            q = q.where(WorkerRun.kind == kind)
        return list(self.s.scalars(q.order_by(WorkerRun.id.desc()).limit(limit).offset(offset)))


class DailyReportRepository:
    def __init__(self, session: Session):
        self.s = session

    def get(self, mode: str, session_date: date) -> DailyReport | None:
        return self.s.scalars(
            select(DailyReport).where(
                DailyReport.mode == mode, DailyReport.session_date == session_date
            )
        ).one_or_none()

    def upsert(self, mode: str, session_date: date, report: dict[str, Any], now: datetime):
        row = self.get(mode, session_date)
        if row is None:
            row = DailyReport(
                mode=mode, session_date=session_date, report=report, created_at=now, updated_at=now
            )
            self.s.add(row)
        else:
            row.report = report
            row.updated_at = now
        self.s.flush()
        return row

    def list(self, *, mode: str | None = None, limit: int = 30, offset: int = 0):
        q = select(DailyReport)
        if mode is not None:
            q = q.where(DailyReport.mode == mode)
        q = q.order_by(DailyReport.session_date.desc()).limit(limit).offset(offset)
        return list(self.s.scalars(q))


class LiveAuthorizationRepository:
    def __init__(self, session: Session):
        self.s = session

    def add(self, **fields: Any) -> LiveAuthorization:
        row = LiveAuthorization(**fields)
        self.s.add(row)
        self.s.flush()
        return row

    def active(self) -> list[LiveAuthorization]:
        q = select(LiveAuthorization).where(LiveAuthorization.revoked_at.is_(None))
        return list(self.s.scalars(q.order_by(LiveAuthorization.id.desc()).with_for_update()))

    def list(self, limit: int = 20) -> list[LiveAuthorization]:
        q = select(LiveAuthorization).order_by(LiveAuthorization.id.desc()).limit(limit)
        return list(self.s.scalars(q))


def paper_trading_days(session: Session, mode: str, sources_like: str = "broker:%") -> list[date]:
    """Sessions with at least one account snapshot recorded from a broker."""
    q = (
        select(AccountSnapshot.session_date)
        .where(AccountSnapshot.mode == mode, AccountSnapshot.source.like(sources_like))
        .distinct()
        .order_by(AccountSnapshot.session_date)
    )
    return list(session.scalars(q))


def snapshots_between(
    session: Session, mode: str, start: datetime, end: datetime
) -> list[AccountSnapshot]:
    q = select(AccountSnapshot).where(
        AccountSnapshot.mode == mode, AccountSnapshot.ts >= start, AccountSnapshot.ts < end
    )
    return list(session.scalars(q.order_by(AccountSnapshot.ts, AccountSnapshot.id)))


def broker_snapshots(session: Session, mode: str) -> list[AccountSnapshot]:
    q = select(AccountSnapshot).where(
        AccountSnapshot.mode == mode, AccountSnapshot.source.like("broker:%")
    )
    return list(session.scalars(q.order_by(AccountSnapshot.ts, AccountSnapshot.id)))
