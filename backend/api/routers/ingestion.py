"""Ingestion jobs (trader role) and ingestion run history."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, status

from backend.api.deps import CurrentUser, get_container, require_trader, require_viewer
from backend.api.schemas import (
    BarIngestRequest,
    EarningsIngestRequest,
    EconomicIngestRequest,
    FilingsIngestRequest,
    FinancialsIngestRequest,
    IngestionRunOut,
    JobOut,
    NewsIngestRequest,
)
from backend.container import AppContainer
from backend.core.enums import Capability
from backend.data.providers.sec_edgar import USER_AGENT_HELP
from backend.database.repositories.system import AuditRepository, IngestionRunRepository

router = APIRouter(prefix="/api/v1/ingestion", tags=["ingestion"])


def _submit(
    container: AppContainer,
    user: CurrentUser,
    kind: str,
    capability: Capability,
    provider: str | None,
    params: dict,
    fn,
) -> JobOut:
    # Fail fast on misconfiguration (unknown provider, missing key) before queueing.
    prov = container.registry.get(capability, provider)
    params = {**params, "provider": prov.name}
    with container.db.session() as s:
        AuditRepository(s).record(
            user.username,
            "ingestion.requested",
            container.clock.now(),
            details={"kind": kind, **params},
        )
    record = container.jobs.submit(kind, params, fn, user.username)
    return JobOut.model_validate(record)


@router.post("/bars", response_model=JobOut, status_code=status.HTTP_202_ACCEPTED)
def ingest_bars(
    body: BarIngestRequest,
    user: CurrentUser = Depends(require_trader),
    container: AppContainer = Depends(get_container),
):
    symbols = body.symbols or container.trading.config.universe.all_symbols()
    for value in (body.start, body.end):
        if value is not None and value.tzinfo is None:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT, "timestamps need a UTC offset"
            )
    params = body.model_dump(mode="json") | {"symbols": symbols}
    return _submit(
        container,
        user,
        "bars",
        Capability.BARS,
        body.provider,
        params,
        lambda: container.ingestion.ingest_bars(
            symbols,
            timeframe=body.timeframe,
            start=body.start,
            end=body.end,
            adjustment=body.adjustment,
            provider=body.provider,
            mode=body.mode,
            triggered_by=user.username,
        ),
    )


@router.post("/news", response_model=JobOut, status_code=status.HTTP_202_ACCEPTED)
def ingest_news(
    body: NewsIngestRequest,
    user: CurrentUser = Depends(require_trader),
    container: AppContainer = Depends(get_container),
):
    symbols = body.symbols or container.trading.config.universe.symbols
    params = body.model_dump(mode="json") | {"symbols": symbols}
    return _submit(
        container,
        user,
        "news",
        Capability.NEWS,
        body.provider,
        params,
        lambda: container.ingestion.ingest_news(
            symbols,
            start=body.start,
            end=body.end,
            provider=body.provider,
            triggered_by=user.username,
        ),
    )


@router.post("/earnings", response_model=JobOut, status_code=status.HTTP_202_ACCEPTED)
def ingest_earnings(
    body: EarningsIngestRequest,
    user: CurrentUser = Depends(require_trader),
    container: AppContainer = Depends(get_container),
):
    symbols = body.symbols or container.trading.config.universe.symbols
    params = body.model_dump(mode="json") | {"symbols": symbols}
    return _submit(
        container,
        user,
        "earnings",
        Capability.EARNINGS,
        body.provider,
        params,
        lambda: container.ingestion.ingest_earnings(
            symbols,
            start=body.start,
            end=body.end,
            provider=body.provider,
            triggered_by=user.username,
        ),
    )


@router.post("/financials", response_model=JobOut, status_code=status.HTTP_202_ACCEPTED)
def ingest_financials(
    body: FinancialsIngestRequest,
    user: CurrentUser = Depends(require_trader),
    container: AppContainer = Depends(get_container),
):
    symbols = body.symbols or container.trading.config.universe.symbols
    params = body.model_dump(mode="json") | {"symbols": symbols}
    return _submit(
        container,
        user,
        "financials",
        Capability.FINANCIALS,
        body.provider,
        params,
        lambda: container.ingestion.ingest_financials(
            symbols, provider=body.provider, triggered_by=user.username
        ),
    )


@router.post("/economic", response_model=JobOut, status_code=status.HTTP_202_ACCEPTED)
def ingest_economic(
    body: EconomicIngestRequest,
    user: CurrentUser = Depends(require_trader),
    container: AppContainer = Depends(get_container),
):
    series = body.series or container.trading.config.data.economic_series
    if not series:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "no economic series configured")
    params = {"series": series, "provider": body.provider}
    return _submit(
        container,
        user,
        "economic",
        Capability.ECONOMIC,
        body.provider,
        params,
        lambda: container.ingestion.ingest_economic(
            series, provider=body.provider, triggered_by=user.username
        ),
    )


@router.post("/filings", response_model=JobOut, status_code=status.HTTP_202_ACCEPTED)
def ingest_filings(
    body: FilingsIngestRequest,
    user: CurrentUser = Depends(require_trader),
    container: AppContainer = Depends(get_container),
):
    """Filing metadata from SEC EDGAR (needs SEC_EDGAR_USER_AGENT)."""
    if container.ingestion.edgar is None:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, USER_AGENT_HELP)
    symbols = body.symbols or container.trading.config.universe.symbols
    forms = body.forms or container.trading.config.ai.sec_edgar.forms
    params = {"symbols": symbols, "forms": list(forms), "provider": "sec_edgar"}
    with container.db.session() as s:
        AuditRepository(s).record(
            user.username,
            "ingestion.requested",
            container.clock.now(),
            details={"kind": "filings", **params},
        )
    record = container.jobs.submit(
        "filings",
        params,
        lambda: container.ingestion.ingest_filings(
            symbols, forms=forms, triggered_by=user.username
        ),
        user.username,
    )
    return JobOut.model_validate(record)


@router.get("/jobs/{job_id}", response_model=JobOut)
def get_job(
    job_id: str,
    _: CurrentUser = Depends(require_viewer),
    container: AppContainer = Depends(get_container),
):
    record = container.jobs.get(job_id)
    if record is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "unknown or expired job")
    return JobOut.model_validate(record)


@router.get("/runs", response_model=list[IngestionRunOut])
def list_runs(
    dataset: str | None = None,
    limit: int = Query(50, ge=1, le=500),
    _: CurrentUser = Depends(require_viewer),
    container: AppContainer = Depends(get_container),
):
    with container.db.session() as s:
        return [
            IngestionRunOut.model_validate(r)
            for r in IngestionRunRepository(s).list(dataset, limit)
        ]


@router.get("/runs/{run_id}", response_model=IngestionRunOut)
def get_run(
    run_id: int,
    _: CurrentUser = Depends(require_viewer),
    container: AppContainer = Depends(get_container),
):
    with container.db.session() as s:
        run = IngestionRunRepository(s).get(run_id)
        if run is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "unknown ingestion run")
        return IngestionRunOut.model_validate(run)
