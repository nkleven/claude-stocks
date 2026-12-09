"""Paper-run history and explicitly confirmed administrator resets."""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from backend.api.deps import CurrentUser, get_container, require_admin, require_viewer
from backend.container import AppContainer
from backend.core.errors import RiskControlStateError
from backend.database.models import PaperRun
from backend.database.repositories.paper_runs import pending_reset, resolve_scope
from backend.execution.paper_reset import PaperAccountReset, request_dict

router = APIRouter(prefix="/api/v1/paper-runs", tags=["paper runs"])


class ResetRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    operation_id: str = Field(min_length=36, max_length=36)
    expected_run_id: int = Field(ge=0)
    label: str = Field(min_length=1, max_length=80)
    reason: str = Field(min_length=3, max_length=500)
    confirmation: str = Field(max_length=32)


@router.get("")
def paper_runs(
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    _: CurrentUser = Depends(require_viewer),
    c: AppContainer = Depends(get_container),
):
    broker = c.broker.name if c.broker else None
    with c.db.session() as s:
        q = select(PaperRun)
        if broker is not None:
            q = q.where(PaperRun.broker == broker)
        rows = list(s.scalars(q.order_by(PaperRun.id.desc()).limit(limit)))
        pending = pending_reset(s, broker)
        try:
            scope = resolve_scope(s, broker)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None
        return {
            "mode": c.settings.trading_mode.value,
            "reset_available": (
                c.settings.trading_mode.value == "paper"
                and c.trader is not None
                and c.broker is not None
                and c.broker.paper
            ),
            "active": scope.document(),
            "pending": request_dict(pending) if pending else None,
            "runs": [
                {
                    "id": r.id,
                    "broker": r.broker,
                    "label": r.label,
                    "started_at": r.started_at.isoformat(),
                    "ended_at": r.ended_at.isoformat() if r.ended_at else None,
                    "actor": r.actor,
                    "reason": r.reason,
                }
                for r in rows
            ],
        }


@router.post("/reset")
def reset_paper_account(
    body: ResetRequest,
    user: CurrentUser = Depends(require_admin),
    c: AppContainer = Depends(get_container),
):
    if c.settings.trading_mode.value != "paper":
        raise HTTPException(403, "Account reset is paper-only; live mode is refused.")
    if c.trader is None or c.broker is None or not c.broker.paper:
        raise HTTPException(409, "Connect a paper broker before resetting its account.")
    try:
        return PaperAccountReset(c.trader, c.reports).run(
            **body.model_dump(),
            actor=user.username,
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    except RiskControlStateError as exc:
        raise HTTPException(409, str(exc)) from None
