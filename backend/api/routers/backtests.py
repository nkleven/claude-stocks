"""Backtests: run (trader) and read (viewer).

Requests are validated before they are queued, so mistakes come back as 400
immediately. Every response that carries a figure also carries the data range,
data provenance (with a synthetic-data flag), the cost model and the
assumptions. Backtests never change the trading config or enable anything.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, status

from backend.api.deps import CurrentUser, get_container, require_trader, require_viewer
from backend.api.schemas import (
    BacktestEquityOut,
    BacktestOut,
    BacktestRequest,
    BacktestSummaryOut,
    BacktestTradesOut,
    CompareRequest,
    JobOut,
    WalkForwardRequest,
)
from backend.backtesting.service import BacktestPlan
from backend.container import AppContainer
from backend.database.models import Backtest
from backend.database.repositories.backtests import BacktestRepository
from backend.database.repositories.system import AuditRepository

router = APIRouter(prefix="/api/v1", tags=["backtests"])


def _queue(
    container: AppContainer,
    user: CurrentUser,
    job_kind: str,
    build: Callable[[], BacktestPlan],
    request: dict[str, Any],
) -> JobOut:
    try:
        plan = build()
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from None
    params = plan.describe()
    with container.db.session() as s:
        AuditRepository(s).record(
            user.username,
            "backtest.requested",
            container.clock.now(),
            details={**params, "request": request},
        )

    def run():  # the job keeps run_id and summary() of the returned result
        return container.backtests.execute(plan, user.username)

    return JobOut.model_validate(container.jobs.submit(job_kind, params, run, user.username))


def _request(body: Any) -> dict[str, Any]:
    # Stored in the audit log; parameter values are research inputs, not secrets.
    return body.model_dump(mode="json", exclude_none=True)


@router.post("/backtests", response_model=JobOut, status_code=status.HTTP_202_ACCEPTED)
def run_backtest(
    body: BacktestRequest,
    user: CurrentUser = Depends(require_trader),
    container: AppContainer = Depends(get_container),
):
    return _queue(
        container,
        user,
        "backtest",
        lambda: container.backtests.plan_backtest(
            strategy=body.strategy,
            start=body.start,
            end=body.end,
            symbols=body.symbols,
            params=body.params,
            initial_capital=body.initial_capital,
        ),
        _request(body),
    )


@router.post("/backtests/walk-forward", response_model=JobOut, status_code=status.HTTP_202_ACCEPTED)
def run_walk_forward(
    body: WalkForwardRequest,
    user: CurrentUser = Depends(require_trader),
    container: AppContainer = Depends(get_container),
):
    return _queue(
        container,
        user,
        "backtest_walk_forward",
        lambda: container.backtests.plan_walk_forward(
            strategy=body.strategy,
            start=body.start,
            end=body.end,
            symbols=body.symbols,
            params=body.params,
            param_grid=body.param_grid,
            train_sessions=body.train_sessions,
            test_sessions=body.test_sessions,
            initial_capital=body.initial_capital,
        ),
        _request(body),
    )


@router.post("/backtests/compare", response_model=JobOut, status_code=status.HTTP_202_ACCEPTED)
def run_compare(
    body: CompareRequest,
    user: CurrentUser = Depends(require_trader),
    container: AppContainer = Depends(get_container),
):
    return _queue(
        container,
        user,
        "backtest_compare",
        lambda: container.backtests.plan_compare(
            start=body.start,
            end=body.end,
            strategies=body.strategies,
            symbols=body.symbols,
            initial_capital=body.initial_capital,
        ),
        _request(body),
    )


@router.get("/backtests", response_model=list[BacktestSummaryOut])
def list_backtests(
    strategy: str | None = None,
    kind: Literal["single", "walk_forward"] | None = None,
    group_id: str | None = None,
    status_: Literal["running", "succeeded", "failed"] | None = Query(None, alias="status"),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    _: CurrentUser = Depends(require_viewer),
    container: AppContainer = Depends(get_container),
):
    with container.db.session() as s:
        rows = BacktestRepository(s).list(
            strategy=strategy,
            kind=kind,
            group_id=group_id,
            status=status_,
            limit=limit,
            offset=offset,
        )
        return [BacktestSummaryOut.from_record(r) for r in rows]


def _get(repo: BacktestRepository, backtest_id: int) -> Backtest:
    row = repo.get(backtest_id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "backtest not found")
    return row


@router.get("/backtests/{backtest_id}", response_model=BacktestOut)
def get_backtest(
    backtest_id: int,
    _: CurrentUser = Depends(require_viewer),
    container: AppContainer = Depends(get_container),
):
    with container.db.session() as s:
        repo = BacktestRepository(s)
        row = _get(repo, backtest_id)
        return BacktestOut.from_record(row, trade_count=repo.count_trades(backtest_id))


@router.get("/backtests/{backtest_id}/trades", response_model=BacktestTradesOut)
def backtest_trades(
    backtest_id: int,
    limit: int = Query(500, ge=1, le=5000),
    offset: int = Query(0, ge=0),
    _: CurrentUser = Depends(require_viewer),
    container: AppContainer = Depends(get_container),
):
    with container.db.session() as s:
        repo = BacktestRepository(s)
        row = _get(repo, backtest_id)
        trades = repo.trades(backtest_id, limit=limit, offset=offset)
        return BacktestTradesOut.from_record(row, trades, repo.count_trades(backtest_id))


@router.get("/backtests/{backtest_id}/equity", response_model=BacktestEquityOut)
def backtest_equity(
    backtest_id: int,
    _: CurrentUser = Depends(require_viewer),
    container: AppContainer = Depends(get_container),
):
    with container.db.session() as s:
        return BacktestEquityOut.from_record(_get(BacktestRepository(s), backtest_id))
