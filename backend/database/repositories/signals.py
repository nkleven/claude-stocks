"""Repositories for strategy runs and signals."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload

from backend.core.enums import RunStatus, SignalAction
from backend.database.models import Instrument, SignalRecord, StrategyRun
from backend.database.repositories.upsert import bulk_upsert

if TYPE_CHECKING:  # typing only: the database layer has no runtime dependency on strategies
    from backend.strategies.base import Signal

MAX_STORED_ERRORS = 200
SIGNAL_KEY = ("instrument_id", "strategy", "params_hash", "timeframe", "as_of")


class StrategyRunRepository:
    def __init__(self, session: Session):
        self.s = session

    def start(
        self,
        *,
        as_of: datetime,
        timeframe: str,
        adjustment: str,
        strategies: list[dict[str, Any]],
        symbols: list[str],
        benchmark: str | None,
        config_sha256: str,
        triggered_by: str,
        now: datetime,
    ) -> StrategyRun:
        run = StrategyRun(
            as_of=as_of,
            timeframe=timeframe,
            adjustment=adjustment,
            status=RunStatus.RUNNING.value,
            strategies=strategies,
            symbols=symbols,
            benchmark=benchmark,
            config_sha256=config_sha256,
            signals_total=0,
            signals_inserted=0,
            actionable=0,
            errors=[],
            triggered_by=triggered_by,
            started_at=now,
        )
        self.s.add(run)
        self.s.flush()
        return run

    def finish(
        self,
        run_id: int,
        *,
        status: RunStatus,
        now: datetime,
        signals_total: int = 0,
        signals_inserted: int = 0,
        actionable: int = 0,
        errors: Sequence[dict[str, Any]] = (),
        error: str | None = None,
    ) -> StrategyRun:
        run = self.s.get(StrategyRun, run_id)
        if run is None:
            raise LookupError(f"strategy run {run_id} not found")
        run.status = status.value
        run.signals_total = signals_total
        run.signals_inserted = signals_inserted
        run.actionable = actionable
        run.errors = list(errors)[:MAX_STORED_ERRORS]
        run.error = error
        run.finished_at = now
        self.s.flush()
        return run

    def get(self, run_id: int) -> StrategyRun | None:
        return self.s.get(StrategyRun, run_id)

    def list(self, limit: int = 50, offset: int = 0) -> list[StrategyRun]:
        q = select(StrategyRun).order_by(StrategyRun.id.desc()).limit(limit).offset(offset)
        return list(self.s.scalars(q))


class SignalRepository:
    def __init__(self, session: Session):
        self.s = session

    def insert(
        self,
        run_id: int,
        signals: Sequence[Signal],
        instrument_ids: Mapping[str, int],
        now: datetime,
    ) -> int:
        """Store signals; a signal already stored for the same instrument, strategy,
        parameters, timeframe and decision time is kept as first recorded."""
        rows: dict[tuple, dict[str, Any]] = {}
        for sig in signals:
            row = {
                "run_id": run_id,
                "instrument_id": instrument_ids[sig.symbol],
                "strategy": sig.strategy,
                "strategy_version": sig.strategy_version,
                "params_hash": sig.params_hash,
                "timeframe": sig.timeframe.value,
                "as_of": sig.as_of,
                "bar_ts": sig.bar_ts,
                "action": sig.action.value,
                "confidence": sig.confidence,
                "confidence_kind": sig.confidence_kind.value,
                "entry_price": sig.entry,
                "stop_price": sig.stop,
                "target_price": sig.target,
                "risk_reward": sig.risk_reward,
                "suggested_position_pct": sig.suggested_position_pct,
                "indicators": dict(sig.indicators),
                "reason": sig.reason,
                "created_at": now,
            }
            rows.setdefault(tuple(row[k] for k in SIGNAL_KEY), row)
        return bulk_upsert(self.s, SignalRecord.__table__, list(rows.values()), SIGNAL_KEY)

    def get(self, signal_id: int) -> SignalRecord | None:
        q = (
            select(SignalRecord)
            .options(joinedload(SignalRecord.instrument))
            .where(SignalRecord.id == signal_id)
        )
        return self.s.scalar(q)

    def list(
        self,
        *,
        symbol: str | None = None,
        strategy: str | None = None,
        action: SignalAction | None = None,
        actionable_only: bool = False,
        run_id: int | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[SignalRecord]:
        q = select(SignalRecord).options(joinedload(SignalRecord.instrument))
        if symbol is not None:
            q = q.join(Instrument, Instrument.id == SignalRecord.instrument_id).where(
                Instrument.symbol == symbol
            )
        if strategy is not None:
            q = q.where(SignalRecord.strategy == strategy)
        if action is not None:
            q = q.where(SignalRecord.action == action.value)
        if actionable_only:
            q = q.where(SignalRecord.action != SignalAction.HOLD.value)
        if run_id is not None:
            q = q.where(SignalRecord.run_id == run_id)
        if since is not None:
            q = q.where(SignalRecord.as_of >= since)
        if until is not None:
            q = q.where(SignalRecord.as_of <= until)
        q = q.order_by(SignalRecord.as_of.desc(), SignalRecord.id.desc())
        return list(self.s.scalars(q.limit(limit).offset(offset)))
