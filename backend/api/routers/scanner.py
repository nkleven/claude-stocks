"""The stock scanner: ranked swing-trade candidates from stored daily data.

A candidate is a setup to review, not an order: entries still go through the
signal pipeline and the risk engine. ``probability_up`` is present only when a
calibrated production model produced it; the ranking ``score`` is not a probability.
"""

from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query

from backend.api.deps import CurrentUser, get_container, require_trader, require_viewer
from backend.container import AppContainer
from backend.core.clock import ensure_utc

router = APIRouter(prefix="/api/v1/scanner", tags=["scanner"])


@router.get("/latest")
def latest(
    _: CurrentUser = Depends(require_viewer),
    container: AppContainer = Depends(get_container),
):
    out = container.scanner.latest()
    if out is None:
        raise HTTPException(404, "no scanner run has completed yet")
    return out


@router.get("/runs")
def runs(
    limit: int = Query(default=50, ge=1, le=500),
    _: CurrentUser = Depends(require_viewer),
    container: AppContainer = Depends(get_container),
):
    return container.scanner.runs(limit)


@router.get("/runs/{run_id}")
def run_detail(
    run_id: int,
    _: CurrentUser = Depends(require_viewer),
    container: AppContainer = Depends(get_container),
):
    out = container.scanner.get(run_id)
    if out is None:
        raise HTTPException(404, "scanner run not found")
    return out


@router.get("/symbols/{symbol}")
def symbol_history(
    symbol: str,
    limit: int = Query(default=100, ge=1, le=1000),
    _: CurrentUser = Depends(require_viewer),
    container: AppContainer = Depends(get_container),
):
    return container.scanner.symbol_history(symbol, limit)


@router.post("/run")
def run(
    as_of: datetime | None = None,
    user: CurrentUser = Depends(require_trader),
    container: AppContainer = Depends(get_container),
):
    if as_of is not None and as_of.tzinfo is None:
        raise HTTPException(422, "as_of must include a timezone")
    return container.scanner.run(ensure_utc(as_of) if as_of else None, triggered_by=user.username)
