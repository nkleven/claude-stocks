"""Paper-run labels and evidence boundaries. No broker or risk-control access."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import SQLColumnExpression, and_, or_, select, update
from sqlalchemy.orm import Session

from backend.database.models import (
    AccountSnapshot,
    Order,
    PaperResetRequest,
    PaperRun,
    Reconciliation,
    RiskDecisionRecord,
    Trade,
    WorkerRun,
)
from backend.database.repositories.system import AuditRepository


def active_run_id(s: Session, mode: str, broker: str | None) -> int | None:
    if mode != "paper" or broker is None:
        return None
    return s.scalar(
        select(PaperRun.id).where(PaperRun.broker == broker, PaperRun.ended_at.is_(None))
    )


def pending_reset(s: Session, broker: str | None = None) -> PaperResetRequest | None:
    q = select(PaperResetRequest).where(PaperResetRequest.status != "completed")
    if broker is not None:
        q = q.where(PaperResetRequest.broker == broker)
    return s.scalar(q.order_by(PaperResetRequest.created_at).limit(1))


def current_run_clause(
    column: SQLColumnExpression[int | None], broker: str | SQLColumnExpression[str]
):
    active = (
        select(PaperRun.id)
        .where(PaperRun.broker == broker, PaperRun.ended_at.is_(None))
        .scalar_subquery()
    )
    legacy = select(PaperRun.id).where(PaperRun.broker == broker, PaperRun.is_legacy.is_(True))
    return or_(
        column == active,
        and_(active.is_(None), or_(column.is_(None), column.in_(legacy))),
    )


@dataclass(frozen=True)
class RunScope:
    id: int | None
    broker: str | None
    label: str
    legacy: bool

    @property
    def report_key(self) -> int:
        # Zero is the pre-tracking report namespace, including in-flight legacy jobs.
        if self.legacy:
            return 0
        assert self.id is not None
        return self.id

    def clause(self, column: SQLColumnExpression[int | None]):
        if not self.legacy:
            return column == self.id
        legacy = select(PaperRun.id).where(PaperRun.is_legacy.is_(True))
        if self.broker is not None:
            legacy = legacy.where(PaperRun.broker == self.broker)
        return or_(column.is_(None), column.in_(legacy))

    def document(self) -> dict[str, Any]:
        return {"id": self.id or 0, "broker": self.broker, "label": self.label}


def resolve_scope(s: Session, broker: str | None = None, run_id: int | None = None) -> RunScope:
    if run_id is not None and run_id > 0:
        row = s.get(PaperRun, run_id)
        if row is None or (broker is not None and row.broker != broker):
            raise ValueError("That paper run does not belong to the selected paper broker.")
        return RunScope(row.id, row.broker, row.label, row.is_legacy)
    if broker is None:
        known = set(s.scalars(select(PaperRun.broker).where(PaperRun.ended_at.is_(None))))
        if not known:
            known = set(s.scalars(select(Order.broker).where(Order.mode == "paper").distinct()))
        if len(known) > 1:
            raise ValueError(
                "Select one paper broker or paper run; account results cannot be combined."
            )
        broker = next(iter(known), None)
    current = active_run_id(s, "paper", broker)
    row = s.get(PaperRun, current) if current is not None else None
    return (
        RunScope(row.id, row.broker, row.label, row.is_legacy)
        if row is not None
        else RunScope(None, broker, "Initial paper run", True)
    )


def rollover(
    s: Session,
    *,
    broker: str,
    expected_run_id: int,
    label: str,
    actor: str,
    reason: str,
    now: datetime,
    account_fingerprint: str | None = None,
) -> PaperRun:
    current = active_run_id(s, "paper", broker)
    if (current or 0) != expected_run_id:
        raise ValueError("The paper run changed. Refresh before requesting another reset.")
    if current is None:
        previous = s.scalar(
            select(PaperRun).where(PaperRun.broker == broker).order_by(PaperRun.id.desc()).limit(1)
        )
        first = s.scalar(
            select(AccountSnapshot.ts)
            .where(AccountSnapshot.mode == "paper", AccountSnapshot.source == f"broker:{broker}")
            .order_by(AccountSnapshot.ts)
            .limit(1)
        )
        legacy = s.scalar(
            select(PaperRun).where(PaperRun.broker == broker, PaperRun.is_legacy.is_(True))
        )
        if legacy is None:
            legacy = PaperRun(
                broker=broker,
                label="Initial paper run",
                is_legacy=True,
                started_at=first or now,
                ended_at=now,
                actor=actor,
                reason=reason,
            )
            s.add(legacy)
            s.flush()
        old = previous or legacy
        for model, condition in (
            (Order, Order.broker == broker),
            (Trade, Trade.entry_order_id.in_(select(Order.id).where(Order.broker == broker))),
            (AccountSnapshot, AccountSnapshot.source == f"broker:{broker}"),
            (Reconciliation, Reconciliation.broker == broker),
            (
                RiskDecisionRecord,
                RiskDecisionRecord.id.in_(
                    select(Order.decision_id).where(
                        Order.broker == broker,
                        Order.decision_id.is_not(None),
                    )
                ),
            ),
            (WorkerRun, WorkerRun.broker == broker),
        ):
            s.execute(
                update(model)
                .where(
                    model.mode == "paper",
                    model.paper_run_id.is_(None),
                    condition,
                )
                .values(paper_run_id=legacy.id)
            )
    else:
        old = s.get(PaperRun, current)
        assert old is not None
        old.ended_at = now
        s.flush()
    new = PaperRun(
        broker=broker,
        account_fingerprint=account_fingerprint or old.account_fingerprint,
        label=label,
        is_legacy=False,
        started_at=now,
        actor=actor,
        reason=reason,
    )
    s.add(new)
    s.flush()
    AuditRepository(s).record(
        actor,
        "paper_run.archived",
        now,
        "paper_run",
        old.id,
        {"reason": reason, "new_run_id": new.id, "broker": broker},
    )
    AuditRepository(s).record(
        actor,
        "paper_run.started",
        now,
        "paper_run",
        new.id,
        {"reason": reason, "previous_run_id": old.id, "broker": broker},
    )
    return new
