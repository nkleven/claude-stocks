"""Strategies, signal generation (trader) and signal/run history (viewer).

Signals are proposals. Nothing here places orders or changes risk limits.
"""

from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query, status

from backend.api.deps import CurrentUser, get_container, require_trader, require_viewer
from backend.api.schemas import (
    IndicatorSnapshotOut,
    JobOut,
    SignalGenerateRequest,
    SignalOut,
    StrategyOut,
    StrategyRunOut,
)
from backend.container import AppContainer
from backend.core.config import normalize_symbol
from backend.core.enums import SignalAction
from backend.database.repositories.signals import SignalRepository, StrategyRunRepository
from backend.database.repositories.system import AuditRepository

router = APIRouter(prefix="/api/v1", tags=["strategies"])


def _symbol(symbol: str) -> str:
    try:
        return normalize_symbol(symbol)
    except ValueError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from None


def _aware(value: datetime | None, name: str) -> None:
    if value is not None and value.tzinfo is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"{name} needs a UTC offset")


@router.get("/strategies", response_model=list[StrategyOut])
def strategies(
    _: CurrentUser = Depends(require_viewer), container: AppContainer = Depends(get_container)
):
    return container.signals.strategy_catalog()


@router.post("/signals/generate", response_model=JobOut, status_code=status.HTTP_202_ACCEPTED)
def generate_signals(
    body: SignalGenerateRequest,
    user: CurrentUser = Depends(require_trader),
    container: AppContainer = Depends(get_container),
):
    _aware(body.as_of, "as_of")
    service = container.signals
    # Validate before queueing so mistakes are reported immediately.
    try:
        as_of = service.resolve_as_of(as_of=body.as_of, session_date=body.session_date)
        selected = service.select_strategies(body.strategies)
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from None
    params = {
        "as_of": as_of.isoformat(),
        "symbols": body.symbols,
        "strategies": [s.name for s in selected],
    }
    with container.db.session() as s:
        AuditRepository(s).record(
            user.username, "signals.requested", container.clock.now(), details=params
        )

    def run():  # the job record keeps run_id and summary() of the returned result
        return service.generate(
            as_of=as_of,
            symbols=body.symbols,
            strategies=params["strategies"],
            triggered_by=user.username,
        )

    return JobOut.model_validate(container.jobs.submit("signals", params, run, user.username))


@router.get("/signals/runs", response_model=list[StrategyRunOut])
def signal_runs(
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
    _: CurrentUser = Depends(require_viewer),
    container: AppContainer = Depends(get_container),
):
    with container.db.session() as s:
        return [
            StrategyRunOut.model_validate(r) for r in StrategyRunRepository(s).list(limit, offset)
        ]


@router.get("/signals/runs/{run_id}", response_model=StrategyRunOut)
def signal_run(
    run_id: int,
    _: CurrentUser = Depends(require_viewer),
    container: AppContainer = Depends(get_container),
):
    with container.db.session() as s:
        run = StrategyRunRepository(s).get(run_id)
        if run is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "run not found")
        return StrategyRunOut.model_validate(run)


@router.get("/signals", response_model=list[SignalOut])
def list_signals(
    symbol: str | None = None,
    strategy: str | None = None,
    action: SignalAction | None = None,
    actionable_only: bool = False,
    run_id: int | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    limit: int = Query(100, ge=1, le=1000),
    offset: int = Query(0, ge=0),
    _: CurrentUser = Depends(require_viewer),
    container: AppContainer = Depends(get_container),
):
    _aware(since, "since")
    _aware(until, "until")
    with container.db.session() as s:
        rows = SignalRepository(s).list(
            symbol=_symbol(symbol) if symbol else None,
            strategy=strategy,
            action=action,
            actionable_only=actionable_only,
            run_id=run_id,
            since=since,
            until=until,
            limit=limit,
            offset=offset,
        )
        return [SignalOut.from_record(r) for r in rows]


@router.get("/signals/{signal_id}", response_model=SignalOut)
def get_signal(
    signal_id: int,
    _: CurrentUser = Depends(require_viewer),
    container: AppContainer = Depends(get_container),
):
    with container.db.session() as s:
        record = SignalRepository(s).get(signal_id)
        if record is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "signal not found")
        return SignalOut.from_record(record)


@router.get("/indicators/{symbol}", response_model=IndicatorSnapshotOut)
def indicators(
    symbol: str,
    as_of: datetime | None = None,
    _: CurrentUser = Depends(require_viewer),
    container: AppContainer = Depends(get_container),
):
    _aware(as_of, "as_of")
    ticker = _symbol(symbol)
    try:
        return container.signals.indicator_snapshot(ticker, as_of)
    except LookupError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from None
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from None
