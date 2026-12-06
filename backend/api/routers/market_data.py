"""Read endpoints: instruments, bars, quotes, data quality, news, earnings, economic data."""

from __future__ import annotations

from datetime import date, datetime

from fastapi import APIRouter, Depends, HTTPException, Query, status

from backend.api.deps import CurrentUser, get_container, require_viewer
from backend.api.schemas import (
    BarOut,
    BarsResponse,
    EarningsOut,
    EconomicOut,
    FreshnessOut,
    InstrumentOut,
    IssueOut,
    NewsOut,
    QuoteResponse,
)
from backend.container import AppContainer
from backend.core.config import normalize_symbol
from backend.core.enums import Adjustment, Timeframe
from backend.database.repositories.market import (
    BarRepository,
    EarningsRepository,
    EconomicRepository,
    InstrumentRepository,
    NewsRepository,
)

router = APIRouter(prefix="/api/v1", tags=["market data"])


def _symbol(symbol: str) -> str:
    try:
        return normalize_symbol(symbol)
    except ValueError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from None


@router.get("/instruments", response_model=list[InstrumentOut])
def list_instruments(
    active_only: bool = False,
    limit: int = Query(500, ge=1, le=5000),
    offset: int = Query(0, ge=0),
    _: CurrentUser = Depends(require_viewer),
    container: AppContainer = Depends(get_container),
):
    with container.db.session() as s:
        return [
            InstrumentOut.model_validate(i)
            for i in InstrumentRepository(s).list(active_only, limit, offset)
        ]


@router.get("/instruments/{symbol}", response_model=InstrumentOut)
def get_instrument(
    symbol: str,
    _: CurrentUser = Depends(require_viewer),
    container: AppContainer = Depends(get_container),
):
    with container.db.session() as s:
        inst = InstrumentRepository(s).get(_symbol(symbol))
        if inst is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "unknown instrument")
        return InstrumentOut.model_validate(inst)


@router.get("/market-data/bars/{symbol}", response_model=BarsResponse)
def get_bars(
    symbol: str,
    timeframe: Timeframe = Timeframe.DAY_1,
    adjustment: Adjustment = Adjustment.ALL,
    start: datetime | None = None,
    end: datetime | None = None,
    as_of: datetime | None = Query(
        None, description="Only bars available at this time (no look-ahead)."
    ),
    limit: int = Query(500, ge=1, le=10_000),
    _: CurrentUser = Depends(require_viewer),
    container: AppContainer = Depends(get_container),
):
    for value in (start, end, as_of):
        if value is not None and value.tzinfo is None:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT, "timestamps need a UTC offset"
            )
    sym = _symbol(symbol)
    with container.db.session() as s:
        inst = InstrumentRepository(s).get(sym)
        if inst is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "no data for this symbol")
        rows = BarRepository(s).get(inst.id, timeframe, adjustment, start, end, as_of, limit)
        bars = [BarOut.model_validate(r) for r in rows]
    return BarsResponse(
        symbol=sym,
        timeframe=timeframe,
        adjustment=adjustment,
        as_of=as_of,
        count=len(bars),
        bars=bars,
    )


@router.get("/market-data/quotes/{symbol}", response_model=QuoteResponse)
def get_quote(
    symbol: str,
    provider: str | None = None,
    fresh: bool = Query(False, description="Bypass the short-lived quote cache."),
    _: CurrentUser = Depends(require_viewer),
    container: AppContainer = Depends(get_container),
):
    result = container.market_data.latest_quote(_symbol(symbol), provider, use_cache=not fresh)
    q = result.quote
    return QuoteResponse(
        symbol=q.symbol,
        provider=q.provider,
        feed_type=q.feed_type.value,
        ts=q.ts,
        received_at=q.received_at,
        age_seconds=round(result.age_seconds, 3),
        bid=q.bid,
        ask=q.ask,
        bid_size=q.bid_size,
        ask_size=q.ask_size,
        last=q.last,
        mid=q.mid,
        spread_pct=q.spread_pct,
        is_stale=result.is_stale,
        usable=result.usable,
        from_cache=result.from_cache,
        issues=[
            IssueOut(code=i.code, severity=i.severity.value, message=i.message)
            for i in result.issues
        ],
    )


@router.get("/data-quality/freshness/{symbol}", response_model=FreshnessOut)
def freshness(
    symbol: str,
    timeframe: Timeframe = Timeframe.DAY_1,
    adjustment: Adjustment = Adjustment.ALL,
    _: CurrentUser = Depends(require_viewer),
    container: AppContainer = Depends(get_container),
):
    sym = _symbol(symbol)
    f = container.market_data.freshness(sym, timeframe, adjustment)
    lag = f.lag if f.lag != float("inf") else None
    return FreshnessOut(
        symbol=sym,
        timeframe=timeframe,
        is_stale=f.is_stale,
        reason=f.reason,
        latest=f.latest,
        lag=lag,
    )


@router.get("/data-quality/gaps/{symbol}")
def gaps(
    symbol: str,
    start: date,
    end: date,
    timeframe: Timeframe = Timeframe.DAY_1,
    adjustment: Adjustment = Adjustment.ALL,
    _: CurrentUser = Depends(require_viewer),
    container: AppContainer = Depends(get_container),
):
    if end < start:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "end before start")
    if timeframe.is_intraday and (end - start).days > 31:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, "intraday gap reports cover at most 31 days"
        )
    sym = _symbol(symbol)
    return {
        "symbol": sym,
        "timeframe": timeframe,
        **container.market_data.gaps(sym, timeframe, adjustment, start, end),
    }


@router.get("/data-quality/coverage")
def coverage(
    _: CurrentUser = Depends(require_viewer), container: AppContainer = Depends(get_container)
):
    with container.db.session() as s:
        return BarRepository(s).coverage()


@router.get("/news", response_model=list[NewsOut])
def news(
    symbol: str | None = None,
    start: datetime | None = None,
    end: datetime | None = None,
    as_of: datetime | None = None,
    limit: int = Query(100, ge=1, le=1000),
    _: CurrentUser = Depends(require_viewer),
    container: AppContainer = Depends(get_container),
):
    with container.db.session() as s:
        rows = NewsRepository(s).list(_symbol(symbol) if symbol else None, start, end, as_of, limit)
        return [NewsOut.model_validate(r) for r in rows]


@router.get("/earnings/{symbol}", response_model=list[EarningsOut])
def earnings(
    symbol: str,
    start: date | None = None,
    end: date | None = None,
    _: CurrentUser = Depends(require_viewer),
    container: AppContainer = Depends(get_container),
):
    with container.db.session() as s:
        inst = InstrumentRepository(s).get(_symbol(symbol))
        if inst is None:
            return []
        return [
            EarningsOut.model_validate(e) for e in EarningsRepository(s).list(inst.id, start, end)
        ]


@router.get("/economic/{series_id}", response_model=list[EconomicOut])
def economic(
    series_id: str,
    as_of: datetime | None = None,
    _: CurrentUser = Depends(require_viewer),
    container: AppContainer = Depends(get_container),
):
    with container.db.session() as s:
        rows = EconomicRepository(s).list(series_id.upper(), as_of)
        return [EconomicOut.model_validate(r) for r in rows]
