"""Authenticated paper autopilot status and entry-only pause/resume."""

from datetime import date, datetime
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field, field_validator

from backend.api.deps import CurrentUser, get_container, require_trader, require_viewer
from backend.api.schemas import MarketClockOut
from backend.container import AppContainer
from backend.core.errors import RiskControlStateError
from backend.execution.overview import OperatorOverview

router = APIRouter(prefix="/api/v1/autopilot", tags=["autopilot"])


class ScheduledJobOut(BaseModel):
    kind: str
    scheduled_at: datetime


class LastRunOut(BaseModel):
    id: int
    status: str
    slot: datetime | None = None
    started_at: datetime
    finished_at: datetime | None
    error: str | None


class AutopilotOut(BaseModel):
    mode: Literal["paper", "live", "backtest"]
    state: Literal["running", "paused", "halted", "stopped"]
    reason: str
    desired_state: Literal["running", "paused", "stopped"]
    updated_at: datetime | None
    updated_by: str | None
    entries_allowed: bool
    exits_allowed: bool
    market_clock: MarketClockOut
    next_job: ScheduledJobOut | None
    last_runs: dict[str, LastRunOut | None]


class ReasonRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str = Field(min_length=3, max_length=500)

    @field_validator("reason")
    @classmethod
    def nonblank(cls, value: str) -> str:
        if len(value.strip()) < 3:
            raise ValueError("Give a reason of at least 3 characters.")
        return value.strip()


@router.get("", response_model=AutopilotOut)
def autopilot_status(
    _: CurrentUser = Depends(require_viewer),
    container: AppContainer = Depends(get_container),
):
    return container.autopilot.status()


@router.get("/strategies")
def strategy_performance(
    _: CurrentUser = Depends(require_viewer),
    container: AppContainer = Depends(get_container),
):
    return container.strategy_performance.status()


@router.get("/overview")
def operator_overview(
    _: CurrentUser = Depends(require_viewer),
    container: AppContainer = Depends(get_container),
):
    return OperatorOverview(
        container.db,
        container.trading,
        container.clock,
        container.calendar,
        container.settings.trading_mode.value,
        container.broker.name if container.broker is not None else None,
    ).build()


@router.get("/watchlist")
def session_watchlist(
    session_date: date | None = None,
    _: CurrentUser = Depends(require_viewer),
    container: AppContainer = Depends(get_container),
):
    day = session_date or container.calendar.local_date(container.clock.now())
    return {
        "watchlist": container.watchlists.get(day),
        "message": "The watchlist freezes at the first paper cycle of the session; "
        "it does not change until the next session.",
    }


@router.post("/strategies/{strategy}/resume")
def resume_strategy(
    strategy: str,
    body: ReasonRequest,
    user: CurrentUser = Depends(require_trader),
    container: AppContainer = Depends(get_container),
):
    try:
        container.strategy_performance.resume(strategy, user.username, body.reason)
    except RiskControlStateError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from None
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from None
    return container.strategy_performance.status()


def _change(container: AppContainer, user: CurrentUser, body: ReasonRequest, *, pause: bool):
    try:
        container.autopilot.change("paused" if pause else "running", user.username, body.reason)
    except RiskControlStateError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from None
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from None
    return container.autopilot.status()


@router.post("/pause", response_model=AutopilotOut)
def pause(
    body: ReasonRequest,
    user: CurrentUser = Depends(require_trader),
    container: AppContainer = Depends(get_container),
):
    return _change(container, user, body, pause=True)


@router.post("/resume", response_model=AutopilotOut)
def resume(
    body: ReasonRequest,
    user: CurrentUser = Depends(require_trader),
    container: AppContainer = Depends(get_container),
):
    return _change(container, user, body, pause=False)
