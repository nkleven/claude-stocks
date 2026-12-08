"""Authenticated stored-only paper operator views."""

from datetime import date
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query

from backend.api.deps import CurrentUser, get_container, require_viewer
from backend.container import AppContainer
from backend.execution.operator_health import OperatorHealth
from backend.execution.operator_records import OperatorRecords

router = APIRouter(prefix="/api/v1/operator", tags=["paper operator"])


def _records(container: AppContainer) -> OperatorRecords:
    return OperatorRecords(
        container.db,
        container.trading,
        container.clock,
        container.calendar,
        container.settings.trading_mode.value,
        container.broker.name if container.broker else None,
    )


@router.get("/positions")
def positions(
    _: CurrentUser = Depends(require_viewer),
    container: AppContainer = Depends(get_container),
):
    return _records(container).positions()


@router.get("/journal")
def journal(
    symbol: str | None = Query(default=None, max_length=16),
    strategy: str | None = Query(default=None, max_length=64),
    status: Literal["open", "closed"] | None = None,
    start: date | None = None,
    end: date | None = None,
    paper_run_id: int | None = Query(default=None, ge=1),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    _: CurrentUser = Depends(require_viewer),
    container: AppContainer = Depends(get_container),
):
    try:
        return _records(container).journal(
            symbol=symbol,
            strategy=strategy,
            status=status,
            start=start,
            end=end,
            run_id=paper_run_id,
            limit=limit,
            offset=offset,
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None


@router.get("/journal/{trade_id}")
def decision_chain(
    trade_id: int,
    paper_run_id: int | None = Query(default=None, ge=1),
    _: CurrentUser = Depends(require_viewer),
    container: AppContainer = Depends(get_container),
):
    try:
        result = _records(container).decision_chain(trade_id, paper_run_id)
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from None
    if result is None:
        raise HTTPException(404, "That trade is not recorded in the selected paper run.")
    return result


@router.get("/health")
def operator_health(
    _: CurrentUser = Depends(require_viewer),
    container: AppContainer = Depends(get_container),
):
    return {
        **OperatorHealth(
            container.db,
            container.cache,
            container.trading,
            container.clock,
            container.calendar,
            container.settings.trading_mode.value,
            container.broker.name if container.broker else None,
        ).build(),
        "database": "ok" if container.db.ping() else "unavailable",
        "cache": "ok" if container.cache.ping() else "unavailable",
        "providers": container.registry.status(),
        "provider_note": "Provider status describes this API process. Worker failures and "
        "stored data freshness show whether scheduled ingestion actually completed.",
    }
