"""Paper (and, behind every gate, live) trading: status, the broker account,
the order journal, trades, reconciliations, worker runs, daily reports and the
live-trading gate.

Roles: viewers read; traders reconcile, run a cycle (``confirm: true``) and may
revoke a live authorization (the safe direction); only an administrator can
authorize live trading, with a reason and ``confirm: true``. Authorizing changes
no setting: the process trades live only when it is started with the live
settings, and nothing here can change the trading mode.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, status

from backend.api.deps import (
    CurrentUser,
    get_container,
    require_admin,
    require_trader,
    require_viewer,
)
from backend.api.schemas import (
    BrokerAccountOut,
    CycleOut,
    CycleRequest,
    LiveAuthorizationOut,
    LiveAuthorizeRequest,
    LiveRevokedOut,
    LiveRevokeRequest,
    LiveStatusOut,
    OrderDetailOut,
    OrderOut,
    ReconcileResultOut,
    ReconciliationOut,
    ReconciliationSummaryOut,
    TradeDetailOut,
    TradeOut,
    TradingStatusOut,
    WorkerRunOut,
)
from backend.container import AppContainer
from backend.core.enums import OrderLeg, OrderStatus
from backend.core.errors import LiveTradingGateError
from backend.execution.reconcile import account_dict, position_dict
from backend.execution.service import TradingService
from backend.risk.service import json_safe

router = APIRouter(prefix="/api/v1/trading", tags=["trading"])

NO_BROKER = "no broker is configured (BROKER=none): set BROKER=simulated or BROKER=alpaca"
STATUS_NOTE = (
    "Paper trading uses simulated fills; paper results do not predict live results. "
    "Nothing here is investment advice or a promise of returns."
)


def _trader(container: AppContainer) -> TradingService:
    if container.trader is None:
        raise HTTPException(status.HTTP_409_CONFLICT, NO_BROKER)
    return container.trader


def _bad_request(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from None


# -- overview ------------------------------------------------------------------------------


@router.get("/status", response_model=TradingStatusOut)
def trading_status(
    _: CurrentUser = Depends(require_viewer),
    container: AppContainer = Depends(get_container),
):
    """From the database only: this never calls the broker."""
    overview = container.records.overview()
    risk = container.risk.status()
    broker = container.broker
    return {
        **overview,
        "broker": container.settings.broker.value,
        "broker_configured": broker is not None,
        "broker_paper": getattr(broker, "paper", None) if broker is not None else None,
        "live_orders_allowed": container.live_gate.status()["live_orders_allowed"],
        "trading_allowed": risk["trading_allowed"],
        "note": STATUS_NOTE,
    }


@router.get("/account", response_model=BrokerAccountOut)
def broker_account(
    _: CurrentUser = Depends(require_viewer),
    container: AppContainer = Depends(get_container),
):
    """The account, positions and market clock as the broker reports them now
    (read-only; the account number is masked)."""
    if container.broker is None:
        raise HTTPException(status.HTTP_409_CONFLICT, NO_BROKER)
    broker = container.broker
    account = broker.get_account()
    positions = broker.get_positions()
    clock = broker.get_clock()
    return {
        "broker": broker.name,
        "paper": broker.paper,
        "account": account_dict(account),
        "positions": [position_dict(p) for p in positions],
        "clock": json_safe(
            {
                "is_open": clock.is_open,
                "timestamp": clock.ts,
                "next_open": clock.next_open,
                "next_close": clock.next_close,
            }
        ),
    }


# -- records -------------------------------------------------------------------------------

OrderStatusName = Literal[tuple(s.value for s in OrderStatus)]  # type: ignore[valid-type]
LegName = Literal[tuple(leg.value for leg in OrderLeg)]  # type: ignore[valid-type]


@router.get("/orders", response_model=list[OrderOut])
def list_orders(
    symbol: str | None = Query(default=None, max_length=16),
    order_status: OrderStatusName | None = Query(default=None, alias="status"),
    leg: LegName | None = None,
    limit: int = Query(default=50, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    paper_run_id: int | None = Query(default=None, ge=1),
    _: CurrentUser = Depends(require_viewer),
    container: AppContainer = Depends(get_container),
):
    return _bad_request(
        container.records.orders,
        symbol=symbol,
        status=order_status,
        leg=leg,
        limit=limit,
        offset=offset,
        run_id=paper_run_id,
    )


@router.get("/orders/{order_id}", response_model=OrderDetailOut)
def get_order(
    order_id: int,
    _: CurrentUser = Depends(require_viewer),
    container: AppContainer = Depends(get_container),
):
    out = container.records.order(order_id)
    if out is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "order not found")
    return out


@router.get("/trades", response_model=list[TradeOut])
def list_trades(
    symbol: str | None = Query(default=None, max_length=16),
    trade_status: Literal["open", "closed"] | None = Query(default=None, alias="status"),
    strategy: str | None = Query(default=None, max_length=64),
    limit: int = Query(default=50, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    paper_run_id: int | None = Query(default=None, ge=1),
    _: CurrentUser = Depends(require_viewer),
    container: AppContainer = Depends(get_container),
):
    return _bad_request(
        container.records.trades,
        symbol=symbol,
        status=trade_status,
        strategy=strategy,
        limit=limit,
        offset=offset,
        run_id=paper_run_id,
    )


@router.get("/trades/{trade_id}", response_model=TradeDetailOut)
def get_trade(
    trade_id: int,
    _: CurrentUser = Depends(require_viewer),
    container: AppContainer = Depends(get_container),
):
    out = container.records.trade(trade_id)
    if out is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "trade not found")
    return out


@router.get("/reconciliations", response_model=list[ReconciliationSummaryOut])
def list_reconciliations(
    limit: int = Query(default=50, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    _: CurrentUser = Depends(require_viewer),
    container: AppContainer = Depends(get_container),
):
    return _bad_request(container.records.reconciliations, limit=limit, offset=offset)


@router.get("/reconciliations/{rec_id}", response_model=ReconciliationOut)
def get_reconciliation(
    rec_id: int,
    _: CurrentUser = Depends(require_viewer),
    container: AppContainer = Depends(get_container),
):
    out = container.records.reconciliation(rec_id)
    if out is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "reconciliation not found")
    return out


@router.get("/worker-runs", response_model=list[WorkerRunOut])
def list_worker_runs(
    kind: Literal[
        "trading_cycle",
        "ingestion",
        "market_analysis",
        "daily_report",
        "news",
        "earnings",
        "instruments",
        "model_maintenance",
    ]
    | None = None,
    limit: int = Query(default=50, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    _: CurrentUser = Depends(require_viewer),
    container: AppContainer = Depends(get_container),
):
    return _bad_request(container.records.worker_runs, kind=kind, limit=limit, offset=offset)


@router.get("/performance")
def performance(
    paper_run_id: int | None = Query(default=None, ge=1),
    _: CurrentUser = Depends(require_viewer),
    container: AppContainer = Depends(get_container),
) -> dict[str, Any]:
    """Realized results per strategy from the trades ledger (with sample sizes)."""
    return _bad_request(container.records.performance, run_id=paper_run_id)


@router.get("/equity")
def equity(
    days: int = Query(default=90, ge=1, le=3650),
    paper_run_id: int | None = Query(default=None, ge=1),
    _: CurrentUser = Depends(require_viewer),
    container: AppContainer = Depends(get_container),
) -> list[dict[str, Any]]:
    """Broker account equity over time (one point per reconciliation)."""
    since = container.clock.now() - timedelta(days=days)
    return _bad_request(container.records.equity, since=since, run_id=paper_run_id)


# -- actions -------------------------------------------------------------------------------


@router.post("/reconcile", response_model=ReconcileResultOut)
def reconcile(
    user: CurrentUser = Depends(require_trader),
    container: AppContainer = Depends(get_container),
):
    """Compare the journal with the broker now: fills, trades, discrepancies, an
    account snapshot and the automatic halts. Places no orders."""
    result = _trader(container).reconcile(triggered_by=user.username)
    return result.summary()


@router.post("/cycle", response_model=CycleOut)
def run_cycle(
    _body: CycleRequest,
    user: CurrentUser = Depends(require_trader),
    container: AppContainer = Depends(get_container),
):
    """One trading cycle for the current slot: reconcile, signals, the risk
    engine, orders, reconcile. Re-running a slot sends nothing twice."""
    result = _bad_request(_trader(container).run_cycle, triggered_by=user.username)
    return result.summary()


# -- daily reports -------------------------------------------------------------------------


@router.get("/reports")
def list_reports(
    limit: int = Query(default=30, ge=1, le=365),
    offset: int = Query(default=0, ge=0),
    paper_run_id: int | None = Query(default=None, ge=1),
    _: CurrentUser = Depends(require_viewer),
    container: AppContainer = Depends(get_container),
) -> list[dict[str, Any]]:
    return _bad_request(
        container.reports.list,
        limit=limit,
        offset=offset,
        run_id=paper_run_id,
    )


@router.get("/reports/period/{period}")
def period_report(
    period: Literal["weekly", "monthly"],
    on: date | None = Query(default=None, description="Any date in the period (default: today)"),
    paper_run_id: int | None = Query(default=None, ge=1),
    _: CurrentUser = Depends(require_viewer),
    container: AppContainer = Depends(get_container),
) -> dict[str, Any]:
    """Weekly or monthly report for this deployment's account mode, built from the
    stored records. Never combined with other modes or with backtests."""
    today = container.calendar.local_date(container.clock.now())
    return _bad_request(container.period_reports.build, period, on or today, run_id=paper_run_id)


@router.get("/reports/{session_date}")
def get_report(
    session_date: date,
    paper_run_id: int | None = Query(default=None, ge=1),
    _: CurrentUser = Depends(require_viewer),
    container: AppContainer = Depends(get_container),
) -> dict[str, Any]:
    out = _bad_request(container.reports.get, session_date, run_id=paper_run_id)
    if out is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no report stored for that date")
    return out


@router.post("/reports/{session_date}")
def generate_report(
    session_date: date,
    user: CurrentUser = Depends(require_trader),
    container: AppContainer = Depends(get_container),
) -> dict[str, Any]:
    """Build (or rebuild) the report for a date from the stored records."""
    today = container.calendar.local_date(container.clock.now())
    if session_date > today:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "that date is in the future")
    return container.reports.generate(session_date, triggered_by=user.username)


# -- the live gate -------------------------------------------------------------------------


@router.get("/live/status", response_model=LiveStatusOut)
def live_status(
    _: CurrentUser = Depends(require_viewer),
    container: AppContainer = Depends(get_container),
):
    """Every live-trading gate, what still blocks live orders, and the paper
    track record (reported as is; meeting the minimums is not evidence of
    profitability)."""
    return container.live_gate.status()


@router.post(
    "/live/authorize", response_model=LiveAuthorizationOut, status_code=status.HTTP_201_CREATED
)
def live_authorize(
    body: LiveAuthorizeRequest,
    user: CurrentUser = Depends(require_admin),
    container: AppContainer = Depends(get_container),
):
    try:
        return container.live_gate.authorize(user.username, body.reason)
    except LiveTradingGateError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from None
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from None


@router.post("/live/revoke", response_model=LiveRevokedOut)
def live_revoke(
    body: LiveRevokeRequest,
    user: CurrentUser = Depends(require_trader),
    container: AppContainer = Depends(get_container),
):
    """Revoke every active authorization. A trader may do this: it only ever
    stops live orders."""
    try:
        return container.live_gate.revoke(user.username, body.reason)
    except LiveTradingGateError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from None
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from None


@router.get("/validation")
def paper_validation(
    _: CurrentUser = Depends(require_viewer),
    container: AppContainer = Depends(get_container),
):
    """The paper-trading validation program's criteria and the results by category
    (paper, simulated, live, backtest; never combined). Informational only: it
    does not authorize live trading."""
    return container.validation.evaluate()
