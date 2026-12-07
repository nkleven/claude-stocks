"""The stock scanner: ranked swing-trade candidates from stored daily data.

A candidate is a setup to review, not an order: entries still go through the
signal pipeline and the risk engine. ``probability_up`` is present only when a
calibrated production model produced it; the ranking ``score`` is not a probability.
Scanner settings are independently versioned; configuring them cannot change risk
or execution policy. The legacy ``runs`` and ``symbols`` reads retain list responses;
new paginated reads expose ``items`` envelopes.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Response

from backend.api.deps import (
    CurrentUser,
    get_container,
    require_admin,
    require_trader,
    require_viewer,
)
from backend.container import AppContainer
from backend.core.clock import ensure_utc
from backend.core.config import ScannerConfig, normalize_symbol
from backend.core.provenance import json_safe

router = APIRouter(prefix="/api/v1/scanner", tags=["scanner"])
RunStatus = Literal["running", "succeeded", "partial", "failed"]


def _error(code: int, kind: str, message: str) -> HTTPException:
    return HTTPException(code, {"code": kind, "message": message})


def _symbol(value: str) -> str:
    try:
        return normalize_symbol(value)
    except ValueError as exc:
        raise _error(422, "invalid_symbol", str(exc)) from None


def _when(value: datetime | None, container: AppContainer) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        raise _error(422, "invalid_timestamp", "as_of must include a timezone")
    value = ensure_utc(value)
    if value > container.clock.now():
        raise _error(422, "invalid_timestamp", "as_of must not be in the future")
    return value


def _get(container: AppContainer, run_id: int | None) -> dict[str, Any]:
    result = container.scanner.get(run_id) if run_id is not None else container.scanner.latest()
    if result is None:
        raise _error(404, "run_not_found", "scanner run not found")
    return result


@router.get("/status")
def status(
    _: CurrentUser = Depends(require_viewer),
    container: AppContainer = Depends(get_container),
):
    return container.scanner.status()


@router.get("/config")
def config(
    _: CurrentUser = Depends(require_viewer),
    container: AppContainer = Depends(get_container),
):
    return container.scanner.get_config()


@router.put("/config")
def configure(
    config: ScannerConfig,
    user: CurrentUser = Depends(require_admin),
    container: AppContainer = Depends(get_container),
):
    """Persist scanner settings only; trading and risk policies are immutable here."""
    return container.scanner.configure(config, actor=user.username)


@router.get("/market-regime")
def market_regime(
    as_of: datetime | None = None,
    _: CurrentUser = Depends(require_viewer),
    container: AppContainer = Depends(get_container),
):
    result, info = container.regime.compute(_when(as_of, container))
    return json_safe({**result.to_dict(), **info})


@router.get("/latest")
def latest(
    _: CurrentUser = Depends(require_viewer),
    container: AppContainer = Depends(get_container),
):
    out = container.scanner.latest()
    if out is None:
        raise _error(404, "run_not_found", "no scanner run has completed yet")
    return out


@router.get("/runs")
def runs(
    limit: int = Query(default=50, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    start: date | None = None,
    end: date | None = None,
    status: RunStatus | None = None,
    _: CurrentUser = Depends(require_viewer),
    container: AppContainer = Depends(get_container),
):
    if start is not None and end is not None and start > end:
        raise _error(422, "invalid_range", "start must not exceed end")
    return container.scanner.runs(limit, offset, start, end, status)


@router.get("/history")
def history(
    limit: int = Query(default=50, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    start: date | None = None,
    end: date | None = None,
    status: RunStatus | None = None,
    _: CurrentUser = Depends(require_viewer),
    container: AppContainer = Depends(get_container),
):
    items = runs(limit, offset, start, end, status, _, container)
    return {"items": items, "limit": limit, "offset": offset}


@router.get("/performance")
def performance(
    _: CurrentUser = Depends(require_viewer),
    container: AppContainer = Depends(get_container),
):
    return container.scanner.performance()


@router.get("/candidates")
def candidates(
    run_id: int | None = Query(default=None, ge=1),
    strategy: str | None = Query(default=None, min_length=1, max_length=100),
    min_score: float = Query(default=0, ge=0, le=100),
    sort_by: Literal["rank", "score", "symbol", "risk_reward", "price"] = "rank",
    order: Literal["asc", "desc"] = "asc",
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    _: CurrentUser = Depends(require_viewer),
    container: AppContainer = Depends(get_container),
):
    selected = _get(container, run_id)
    items = [
        {**item, "run_id": selected["id"]}
        for item in selected["candidates"]
        if item["score"] >= min_score and (strategy is None or item["strategy"] == strategy)
    ]
    present = [item for item in items if item.get(sort_by) is not None]
    missing = [item for item in items if item.get(sort_by) is None]
    items = sorted(present, key=lambda item: item[sort_by], reverse=order == "desc") + missing
    return {
        "items": items[offset : offset + limit],
        "total": len(items),
        "run_id": selected["id"],
        "limit": limit,
        "offset": offset,
    }


@router.get("/candidates/{symbol}")
def candidate_detail(
    symbol: str,
    run_id: int | None = Query(default=None, ge=1),
    limit: int = Query(default=100, ge=1, le=1000),
    _: CurrentUser = Depends(require_viewer),
    container: AppContainer = Depends(get_container),
):
    """Read an exact stored snapshot, with ranking history through the requested run."""
    symbol = _symbol(symbol)
    selected = _get(container, run_id)
    item = next((c for c in selected["candidates"] if c["symbol"] == symbol), None)
    if item is None:
        raise _error(404, "candidate_not_found", "symbol is not a candidate in this run")
    return {
        **item,
        "run_id": selected["id"],
        "session_date": selected["session_date"],
        "history": container.scanner.symbol_history(symbol, limit, run_id=run_id),
    }


@router.get("/runs/{run_id}/evaluations")
def evaluations(
    run_id: int = Path(ge=1),
    limit: int = Query(default=100, ge=1, le=1000),
    offset: int = Query(default=0, ge=0),
    status: Literal[
        "eligible",
        "excluded",
        "published",
        "qualified",
        "risk_rejected",
        "quality_rejected",
        "no_setup",
    ]
    | None = None,
    _: CurrentUser = Depends(require_viewer),
    container: AppContainer = Depends(get_container),
):
    _get(container, run_id)
    return container.scanner.evaluations(run_id, limit, offset, status)


@router.post("/runs/{run_id}/recover")
def recover(
    run_id: int = Path(ge=1),
    user: CurrentUser = Depends(require_admin),
    container: AppContainer = Depends(get_container),
):
    _get(container, run_id)
    try:
        return container.scanner.recover(run_id, actor=user.username)
    except LookupError:
        raise _error(404, "run_not_found", "scanner run not found") from None
    except ValueError as exc:
        raise _error(409, "recovery_refused", str(exc)) from None


@router.get("/runs/{run_id}")
def run_detail(
    run_id: int = Path(ge=1),
    _: CurrentUser = Depends(require_viewer),
    container: AppContainer = Depends(get_container),
):
    return _get(container, run_id)


@router.get("/symbols/{symbol}")
def symbol_history(
    symbol: str,
    limit: int = Query(default=100, ge=1, le=1000),
    run_id: int | None = Query(default=None, ge=1),
    _: CurrentUser = Depends(require_viewer),
    container: AppContainer = Depends(get_container),
):
    if run_id is not None:
        _get(container, run_id)
    return container.scanner.symbol_history(_symbol(symbol), limit, run_id=run_id)


@dataclass
class _ScanJobResult:
    result: dict[str, Any]

    @property
    def run_id(self) -> int:
        return self.result["id"]

    def summary(self) -> dict[str, Any]:
        return self.result


@router.post("/run")
def run(
    response: Response,
    as_of: datetime | None = None,
    rerun: bool = False,
    background: bool = False,
    user: CurrentUser = Depends(require_trader),
    container: AppContainer = Depends(get_container),
):
    """Scan synchronously by default, or return a job accepted by the existing job API.

    Identical session requests reuse their stored run unless ``rerun`` is explicit.
    A completed job can contain a failed or partial scan; inspect its result status.
    """
    when = _when(as_of, container)
    if background:
        response.status_code = 202
        return container.jobs.submit(
            "scanner",
            {"as_of": when.isoformat() if when else None, "rerun": rerun},
            lambda: _ScanJobResult(
                container.scanner.run(when, triggered_by=user.username, rerun=rerun)
            ),
            submitted_by=user.username,
        )
    return container.scanner.run(when, triggered_by=user.username, rerun=rerun)
