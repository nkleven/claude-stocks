"""Repositories for backtests and their simulated trades."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from backend.database.models import Backtest, BacktestTrade

if TYPE_CHECKING:  # typing only: the database layer has no runtime dependency on backtesting
    from backend.backtesting.engine import Trade


class BacktestRepository:
    def __init__(self, session: Session):
        self.s = session

    def start(self, **fields: Any) -> Backtest:
        row = Backtest(status="running", **fields)
        self.s.add(row)
        self.s.flush()
        return row

    def finish(self, backtest_id: int, *, now: datetime, **fields: Any) -> Backtest:
        row = self._require(backtest_id)
        for key, value in fields.items():
            setattr(row, key, value)
        row.status = "succeeded"
        row.finished_at = now
        self.s.flush()
        return row

    def fail(self, backtest_id: int, *, now: datetime, error: str) -> Backtest:
        row = self._require(backtest_id)
        row.status = "failed"
        row.error = error
        row.finished_at = now
        self.s.flush()
        return row

    def _require(self, backtest_id: int) -> Backtest:
        row = self.s.get(Backtest, backtest_id)
        if row is None:
            raise LookupError(f"backtest {backtest_id} not found")
        return row

    def get(self, backtest_id: int) -> Backtest | None:
        return self.s.get(Backtest, backtest_id)

    def list(
        self,
        *,
        strategy: str | None = None,
        kind: str | None = None,
        group_id: str | None = None,
        status: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[Backtest]:
        q = select(Backtest)
        if strategy is not None:
            q = q.where(Backtest.strategy == strategy)
        if kind is not None:
            q = q.where(Backtest.kind == kind)
        if group_id is not None:
            q = q.where(Backtest.group_id == group_id)
        if status is not None:
            q = q.where(Backtest.status == status)
        q = q.order_by(Backtest.id.desc()).limit(limit).offset(offset)
        return list(self.s.scalars(q))

    def add_trades(self, backtest_id: int, trades: Iterable[tuple[int | None, Trade]]) -> int:
        rows = [
            BacktestTrade(
                backtest_id=backtest_id,
                window=window,
                symbol=t.symbol,
                side="long",
                qty=t.qty,
                entry_decision_at=t.entry_decision_at,
                entry_session=t.entry_session,
                entry_price=t.entry_price,
                stop_price=t.stop,
                target_price=t.target,
                exit_session=t.exit_session,
                exit_price=t.exit_price,
                exit_reason=t.exit_reason,
                gross_pnl=t.gross_pnl,
                commission=t.commission,
                slippage_cost=t.slippage_cost,
                net_pnl=t.net_pnl,
                return_pct=t.return_pct,
                bars_held=t.bars_held,
                confidence=t.confidence,
                entry_reason=t.entry_reason,
            )
            for window, t in trades
        ]
        self.s.add_all(rows)
        self.s.flush()
        return len(rows)

    def trades(self, backtest_id: int, *, limit: int = 500, offset: int = 0) -> list[BacktestTrade]:
        q = (
            select(BacktestTrade)
            .where(BacktestTrade.backtest_id == backtest_id)
            .order_by(BacktestTrade.entry_session, BacktestTrade.id)
            .limit(limit)
            .offset(offset)
        )
        return list(self.s.scalars(q))

    def count_trades(self, backtest_id: int) -> int:
        q = select(func.count()).where(BacktestTrade.backtest_id == backtest_id)
        return int(self.s.scalar(q) or 0)
