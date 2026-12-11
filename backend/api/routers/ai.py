"""Prediction models, sentiment, events and filings.

Roles: reading anything needs a login (viewer). Training, comparisons, scoring
and event detection are research actions (trader); they never change what is
used. Approving, promoting, retiring and rolling back a model change what
strategies may use, so they need an administrator, a reason and
``confirm: true``. No endpoint can change a risk limit or let a model place an
order: model outputs are strategy inputs, and every order passes the risk engine.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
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
    DetectEventsRequest,
    EventOut,
    FilingOut,
    JobOut,
    ModelDecisionRequest,
    ModelOut,
    ModelSummaryOut,
    PaperModelRollbackRequest,
    PredictionOut,
    SentimentOut,
    TrainModelRequest,
)
from backend.container import AppContainer
from backend.core.enums import TradingMode
from backend.core.errors import ConfigurationError, ModelArtifactError, ModelRegistryError
from backend.database.repositories.system import AuditRepository

router = APIRouter(prefix="/api/v1/ai", tags=["ai"])


@dataclass
class _JobResult:
    run_id: int | None
    data: dict[str, Any]

    def summary(self) -> dict[str, Any]:
        return self.data


def _call(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except LookupError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc).strip("'")) from None
    except (ModelRegistryError, ModelArtifactError) as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from None
    except ConfigurationError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from None
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from None


def _aware(value: datetime | None) -> datetime | None:
    if value is not None and value.tzinfo is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "timestamps need a UTC offset")
    return value


# -- models ----------------------------------------------------------------------------------


@router.post("/models/train", response_model=JobOut, status_code=status.HTTP_202_ACCEPTED)
def train_model(
    body: TrainModelRequest,
    user: CurrentUser = Depends(require_trader),
    container: AppContainer = Depends(get_container),
):
    """Queue a training job. The result is a *candidate* with its out-of-sample
    evaluation, calibration report and validation checks."""
    plan = _call(container.ai.plan, **body.model_dump(exclude_none=True))
    params = plan.describe()
    with container.db.session() as s:
        AuditRepository(s).record(
            user.username, "ai.training_requested", container.clock.now(), details=params
        )

    def run():
        return container.ai.train(plan, user.username)

    return JobOut.model_validate(container.jobs.submit("ai_train", params, run, user.username))


@router.get("/models", response_model=list[ModelSummaryOut])
def list_models(
    name: str | None = Query(default=None, max_length=64),
    status_: Literal["candidate", "approved", "production", "retired"] | None = Query(
        default=None, alias="status"
    ),
    target: Literal["direction", "volatility", "trend", "momentum"] | None = None,
    limit: int = Query(default=50, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    _: CurrentUser = Depends(require_viewer),
    container: AppContainer = Depends(get_container),
):
    return container.ai.list_models(
        name=name, status=status_, target=target, limit=limit, offset=offset
    )


@router.get("/models/production", response_model=list[ModelSummaryOut])
def production_models(
    _: CurrentUser = Depends(require_viewer),
    container: AppContainer = Depends(get_container),
):
    return container.ai.production()


@router.get("/models/{model_id}", response_model=ModelOut)
def get_model(
    model_id: int,
    _: CurrentUser = Depends(require_viewer),
    container: AppContainer = Depends(get_container),
):
    out = container.ai.get_model(model_id)
    if out is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "model not found")
    return out


@router.post(
    "/models/{model_id}/compare", response_model=JobOut, status_code=status.HTTP_202_ACCEPTED
)
def compare_model(
    model_id: int,
    user: CurrentUser = Depends(require_trader),
    container: AppContainer = Depends(get_container),
):
    """Queue a champion/challenger comparison on identical rows and folds."""
    if container.ai.get_model(model_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "model not found")

    def run():
        out = container.ai.compare(model_id, user.username)
        return _JobResult(
            out["id"],
            {
                "comparison_id": out["id"],
                "challenger_id": out["challenger_id"],
                "champion_id": out["champion_id"],
                "challenger_better": out["challenger_better"],
                "improvement": out["improvement"],
            },
        )

    params = {"challenger_id": model_id}
    return JobOut.model_validate(container.jobs.submit("ai_compare", params, run, user.username))


@router.post("/models/{model_id}/approve", response_model=ModelOut)
def approve_model(
    model_id: int,
    body: ModelDecisionRequest,
    user: CurrentUser = Depends(require_admin),
    container: AppContainer = Depends(get_container),
):
    """Approve a candidate that passed every validation check."""
    return _call(container.ai.approve, model_id, user.username, body.reason)


@router.post("/models/{model_id}/promote", response_model=ModelOut)
def promote_model(
    model_id: int,
    body: ModelDecisionRequest,
    user: CurrentUser = Depends(require_admin),
    container: AppContainer = Depends(get_container),
):
    """Make an approved model the production model of its family. Needs a won
    comparison against the current champion; the champion is retired."""
    return _call(container.ai.promote, model_id, user.username, body.reason)


@router.post("/models/{model_id}/retire", response_model=ModelOut)
def retire_model(
    model_id: int,
    body: ModelDecisionRequest,
    user: CurrentUser = Depends(require_admin),
    container: AppContainer = Depends(get_container),
):
    return _call(container.ai.retire, model_id, user.username, body.reason)


@router.post("/families/{name}/rollback", response_model=ModelOut)
def rollback_family(
    name: str,
    body: ModelDecisionRequest,
    user: CurrentUser = Depends(require_admin),
    container: AppContainer = Depends(get_container),
):
    """Retire the production model of ``name`` and restore the one it replaced."""
    return _call(container.ai.rollback, name, user.username, body.reason)


@router.post("/paper/families/{name}/rollback", response_model=ModelOut)
def rollback_paper_family(
    name: str,
    body: PaperModelRollbackRequest,
    user: CurrentUser = Depends(require_admin),
    container: AppContainer = Depends(get_container),
):
    _require_paper(container)
    return _call(
        container.ai.rollback_paper,
        name,
        user.username,
        body.reason,
        expected_model_id=body.expected_model_id,
    )


def _require_paper(container: AppContainer) -> None:
    if (
        container.settings.trading_mode is not TradingMode.PAPER
        or container.ai.mode is not TradingMode.PAPER
    ):
        raise HTTPException(403, "Paper model controls refuse live or unknown mode.")


@router.post("/paper/models/{model_id}/compare", response_model=JobOut, status_code=202)
def compare_paper_model(
    model_id: int,
    user: CurrentUser = Depends(require_trader),
    container: AppContainer = Depends(get_container),
):
    _require_paper(container)
    return compare_model(model_id, user, container)


@router.post("/paper/models/{model_id}/{action}", response_model=ModelOut)
def decide_paper_model(
    model_id: int,
    action: Literal["approve", "promote"],
    body: ModelDecisionRequest,
    user: CurrentUser = Depends(require_admin),
    container: AppContainer = Depends(get_container),
):
    _require_paper(container)
    decision = container.ai.approve if action == "approve" else container.ai.promote
    return _call(decision, model_id, user.username, body.reason)


@router.get("/predict/{symbol}", response_model=PredictionOut)
def predict(
    symbol: str,
    name: str | None = Query(default=None, max_length=64, description="e.g. direction-5d"),
    model_id: int | None = None,
    as_of: datetime | None = None,
    _: CurrentUser = Depends(require_viewer),
    container: AppContainer = Depends(get_container),
):
    """The production model's output for ``symbol`` from bars available at ``as_of``
    (default now). With ``model_id``, any model; non-production output is labelled."""
    return _call(container.ai.predict, symbol, name=name, model_id=model_id, as_of=_aware(as_of))


@router.get("/forecast/{symbol}")
def forecast(
    symbol: str,
    as_of: datetime | None = None,
    _: CurrentUser = Depends(require_viewer),
    container: AppContainer = Depends(get_container),
):
    """Multi-horizon (2/5/10-session) forecast from the production models of the
    suite. Quantities without a production model are reported missing; a
    probability is shown only when it is calibrated."""
    return _call(container.ai.forecast, symbol, as_of=_aware(as_of))


# -- sentiment, events, filings -----------------------------------------------------------------


@router.get("/sentiment/{symbol}", response_model=SentimentOut)
def sentiment(
    symbol: str,
    as_of: datetime | None = None,
    lookback_hours: int | None = Query(default=None, ge=1, le=24 * 30),
    _: CurrentUser = Depends(require_viewer),
    container: AppContainer = Depends(get_container),
):
    return _call(
        container.text.symbol_sentiment,
        symbol,
        as_of=_aware(as_of),
        lookback_hours=lookback_hours,
    )


@router.post("/sentiment/score")
def score_articles(
    limit: int = Query(default=5000, ge=1, le=100_000),
    user: CurrentUser = Depends(require_trader),
    container: AppContainer = Depends(get_container),
) -> dict[str, Any]:
    """Store local sentiment scores for news articles that have none."""
    return container.text.score_articles(limit=limit, actor=user.username)


@router.post("/filings/score", response_model=JobOut, status_code=status.HTTP_202_ACCEPTED)
def score_filings(
    limit: int = Query(default=50, ge=1, le=1000),
    user: CurrentUser = Depends(require_trader),
    container: AppContainer = Depends(get_container),
):
    """Queue a job that downloads and scores unscored filing documents from EDGAR."""
    if container.text.edgar is None:
        _call(container.text.score_filings)  # raises the configuration error (503)

    def run():
        return _JobResult(None, container.text.score_filings(limit=limit, actor=user.username))

    params = {"limit": limit}
    return JobOut.model_validate(
        container.jobs.submit("ai_score_filings", params, run, user.username)
    )


@router.get("/filings", response_model=list[FilingOut])
def list_filings(
    symbol: str | None = Query(default=None, max_length=16),
    form: str | None = Query(default=None, max_length=16),
    as_of: datetime | None = None,
    limit: int = Query(default=50, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    _: CurrentUser = Depends(require_viewer),
    container: AppContainer = Depends(get_container),
):
    return _call(
        container.text.list_filings,
        symbol=symbol,
        form=form,
        as_of=_aware(as_of),
        limit=limit,
        offset=offset,
    )


@router.post("/events/detect")
def detect_events(
    body: DetectEventsRequest,
    user: CurrentUser = Depends(require_trader),
    container: AppContainer = Depends(get_container),
) -> dict[str, Any]:
    """Run the rule-based detectors over news, earnings and filings (idempotent)."""
    return container.text.detect_events(since=_aware(body.since), actor=user.username)


@router.get("/events", response_model=list[EventOut])
def list_events(
    symbol: str | None = Query(default=None, max_length=16),
    event_type: str | None = Query(default=None, max_length=32),
    source: Literal["news", "earnings", "sec_filing"] | None = None,
    start: datetime | None = None,
    as_of: datetime | None = None,
    limit: int = Query(default=50, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    _: CurrentUser = Depends(require_viewer),
    container: AppContainer = Depends(get_container),
):
    return _call(
        container.text.list_events,
        symbol=symbol,
        event_type=event_type,
        source=source,
        start=_aware(start),
        as_of=_aware(as_of),
        limit=limit,
        offset=offset,
    )


@router.get("/monitoring")
def model_monitoring(
    model_id: int | None = None,
    _: CurrentUser = Depends(require_viewer),
    container: AppContainer = Depends(get_container),
):
    """Live performance of production (and retired) models against realized
    outcomes, calibration, by-regime results and drift findings. Read-only."""
    return container.monitor.report(model_id)


@router.post("/monitoring/run")
def run_model_monitoring(
    _: CurrentUser = Depends(require_trader),
    container: AppContainer = Depends(get_container),
):
    """Resolve due prediction labels and notify drift. Changes no model."""
    return container.monitor.run()


# -- claude_trader (paper only) --------------------------------------------------------------


def _claude(container: AppContainer):
    if container.claude_trader is None:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "claude_trader is unavailable")
    return container.claude_trader


@router.get("/claude-trader")
def claude_trader_summary(
    limit: int = Query(default=10, ge=1, le=50),
    _: CurrentUser = Depends(require_viewer),
    container: AppContainer = Depends(get_container),
):
    """The paper-only Claude trader: latest decisions with reasons, month-to-date
    estimated cost against the budget, and the win/loss summary of its trades."""
    return _claude(container).summary(limit)


@router.get("/claude-trader/calls/{call_id}")
def claude_trader_call(
    call_id: int,
    _: CurrentUser = Depends(require_viewer),
    container: AppContainer = Depends(get_container),
):
    doc = _claude(container).call(call_id)
    if doc is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no such claude_trader call")
    return doc
