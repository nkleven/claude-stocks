"""Repositories for the risk controls, account snapshots and risk decisions.

``RiskStateRepository.lock`` reads the single control row for update, so two
processes changing the kill switch or the halt at the same moment are applied
one after the other (PostgreSQL row lock; SQLite serialises writers anyway).
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from backend.database.models import AccountSnapshot, RiskDecisionRecord, RiskState

STATE_ID = 1


class RiskStateRepository:
    def __init__(self, session: Session):
        self.s = session

    def get(self) -> RiskState | None:
        return self.s.get(RiskState, STATE_ID)

    def lock(self, now: datetime) -> RiskState:
        """The control row, locked for this transaction. Created (both switches off)
        if a database was built without the migration that seeds it."""
        row = self.s.scalars(
            select(RiskState).where(RiskState.id == STATE_ID).with_for_update()
        ).one_or_none()
        if row is not None:
            return row
        try:
            with self.s.begin_nested():
                self.s.add(
                    RiskState(
                        id=STATE_ID,
                        kill_switch=False,
                        halted=False,
                        halt_details={},
                        updated_at=now,
                    )
                )
        except IntegrityError:  # created concurrently by another process
            pass
        return self.s.scalars(
            select(RiskState).where(RiskState.id == STATE_ID).with_for_update()
        ).one()


class AccountSnapshotRepository:
    def __init__(self, session: Session):
        self.s = session

    def add(self, **fields: Any) -> AccountSnapshot:
        row = AccountSnapshot(**fields)
        self.s.add(row)
        self.s.flush()
        return row

    def latest(self, mode: str) -> AccountSnapshot | None:
        q = (
            select(AccountSnapshot)
            .where(AccountSnapshot.mode == mode)
            .order_by(AccountSnapshot.ts.desc(), AccountSnapshot.id.desc())
            .limit(1)
        )
        return self.s.scalars(q).one_or_none()

    def last_before(self, mode: str, ts: datetime) -> AccountSnapshot | None:
        """The latest snapshot strictly before ``ts`` (e.g. a session's open)."""
        q = (
            select(AccountSnapshot)
            .where(AccountSnapshot.mode == mode, AccountSnapshot.ts < ts)
            .order_by(AccountSnapshot.ts.desc(), AccountSnapshot.id.desc())
            .limit(1)
        )
        return self.s.scalars(q).one_or_none()

    def first_in_session(self, mode: str, session_date: date) -> AccountSnapshot | None:
        q = (
            select(AccountSnapshot)
            .where(AccountSnapshot.mode == mode, AccountSnapshot.session_date == session_date)
            .order_by(AccountSnapshot.ts, AccountSnapshot.id)
            .limit(1)
        )
        return self.s.scalars(q).one_or_none()


class RiskDecisionRepository:
    def __init__(self, session: Session):
        self.s = session

    def add(self, **fields: Any) -> RiskDecisionRecord:
        row = RiskDecisionRecord(**fields)
        self.s.add(row)
        self.s.flush()
        return row

    def get(self, decision_id: int) -> RiskDecisionRecord | None:
        return self.s.get(RiskDecisionRecord, decision_id)

    def by_key(self, mode: str, idempotency_key: str) -> RiskDecisionRecord | None:
        q = select(RiskDecisionRecord).where(
            RiskDecisionRecord.mode == mode, RiskDecisionRecord.idempotency_key == idempotency_key
        )
        return self.s.scalars(q).one_or_none()

    def list(
        self,
        *,
        mode: str | None = None,
        symbol: str | None = None,
        approved: bool | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[RiskDecisionRecord]:
        q = select(RiskDecisionRecord)
        if mode is not None:
            q = q.where(RiskDecisionRecord.mode == mode)
        if symbol is not None:
            q = q.where(RiskDecisionRecord.symbol == symbol)
        if approved is not None:
            q = q.where(RiskDecisionRecord.approved == approved)
        q = q.order_by(RiskDecisionRecord.id.desc()).limit(limit).offset(offset)
        return list(self.s.scalars(q))
