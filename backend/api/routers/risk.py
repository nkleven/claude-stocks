"""Risk controls: status (viewer), kill switch (trader on, admin off), halt reset
(admin), dry-run evaluations (trader) and stored decisions (viewer).

Nothing here changes a risk limit: limits come from the trading config, which
is read once at startup and frozen. Turning the kill switch off and resetting a
halt allow trading again, so both need an administrator, a reason and an
explicit ``confirm: true``. A dry run evaluates an order you describe and
stores the decision with every check; it never places an order.
"""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, status

from backend.api.deps import (
    CurrentUser,
    get_container,
    require_admin,
    require_trader,
    require_viewer,
)
from backend.api.schemas import (
    ConfirmedReasonRequest,
    KillSwitchOnRequest,
    RiskDecisionOut,
    RiskDecisionSummaryOut,
    RiskEvaluateRequest,
    RiskStatusOut,
)
from backend.container import AppContainer
from backend.core.errors import DuplicateOrderError, RiskControlStateError
from backend.core.logging import get_logger
from backend.risk.service import HoldingInput, PendingInput, PortfolioInput, ProposalInput

log = get_logger(__name__)

router = APIRouter(prefix="/api/v1/risk", tags=["risk"])


@router.get("/status", response_model=RiskStatusOut)
def risk_status(
    _: CurrentUser = Depends(require_viewer),
    container: AppContainer = Depends(get_container),
):
    return container.risk.status()


@router.post("/kill-switch/activate", response_model=RiskStatusOut)
def activate_kill_switch(
    body: KillSwitchOnRequest,
    user: CurrentUser = Depends(require_trader),
    container: AppContainer = Depends(get_container),
):
    """Block every order, exits included, until an administrator turns it off."""
    try:
        out = container.risk.activate_kill_switch(user.username, body.reason)
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from None
    if container.trader is not None:
        # Cancel resting entries now rather than at the next cycle. A failure here
        # does not undo the kill switch: the worker retries on every reconciliation.
        try:
            container.trader.apply_controls(triggered_by=user.username)
        except Exception:
            log.exception("emergency procedure after the kill switch failed")
    return out


@router.post("/kill-switch/deactivate", response_model=RiskStatusOut)
def deactivate_kill_switch(
    body: ConfirmedReasonRequest,
    user: CurrentUser = Depends(require_admin),
    container: AppContainer = Depends(get_container),
):
    try:
        return container.risk.deactivate_kill_switch(user.username, body.reason)
    except RiskControlStateError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from None
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from None


@router.post("/halt/reset", response_model=RiskStatusOut)
def reset_halt(
    body: ConfirmedReasonRequest,
    user: CurrentUser = Depends(require_admin),
    container: AppContainer = Depends(get_container),
):
    """Clear an automatic halt. The limits stay as configured; the daily-loss
    reference and the drawdown peak are re-based to the latest equity."""
    try:
        return container.risk.reset_halt(user.username, body.reason)
    except RiskControlStateError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from None
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from None


@router.post("/evaluate", response_model=RiskDecisionOut, status_code=status.HTTP_201_CREATED)
def evaluate(
    body: RiskEvaluateRequest,
    user: CurrentUser = Depends(require_trader),
    container: AppContainer = Depends(get_container),
):
    p, pf = body.proposal, body.portfolio
    proposal = ProposalInput(**p.model_dump())
    portfolio = PortfolioInput(
        **pf.model_dump(exclude={"holdings", "pending"}),
        holdings=[HoldingInput(**h.model_dump()) for h in pf.holdings],
        pending=[PendingInput(**o.model_dump()) for o in pf.pending],
    )
    try:
        return container.risk.evaluate(proposal, portfolio, user.username)
    except DuplicateOrderError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from None
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from None


@router.get("/decisions", response_model=list[RiskDecisionSummaryOut])
def list_decisions(
    mode: Literal["dry_run", "paper", "live"] | None = None,
    symbol: str | None = Query(default=None, max_length=16),
    approved: bool | None = None,
    limit: int = Query(default=50, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    _: CurrentUser = Depends(require_viewer),
    container: AppContainer = Depends(get_container),
):
    try:
        return container.risk.list_decisions(
            mode=mode, symbol=symbol, approved=approved, limit=limit, offset=offset
        )
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from None


@router.get("/decisions/{decision_id}", response_model=RiskDecisionOut)
def get_decision(
    decision_id: int,
    _: CurrentUser = Depends(require_viewer),
    container: AppContainer = Depends(get_container),
):
    out = container.risk.get_decision(decision_id)
    if out is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "risk decision not found")
    return out
