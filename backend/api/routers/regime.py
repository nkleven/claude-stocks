"""Market regime: the stored history, a live computation, and recording.

The regime only feeds the human-configured policy in ``regime:`` (which can block
entries or reduce the gross-exposure limit). No endpoint changes that policy.
"""

from __future__ import annotations

from datetime import date, datetime

from fastapi import APIRouter, Depends, HTTPException, Query

from backend.api.deps import CurrentUser, get_container, require_trader, require_viewer
from backend.container import AppContainer
from backend.core.clock import ensure_utc
from backend.core.provenance import json_safe

router = APIRouter(prefix="/api/v1/regime", tags=["regime"])


@router.get("")
def latest(
    _: CurrentUser = Depends(require_viewer),
    container: AppContainer = Depends(get_container),
):
    row = container.regime.latest()
    if row is None:
        raise HTTPException(404, "no regime has been recorded yet")
    return row


@router.get("/current")
def current(
    as_of: datetime | None = None,
    _: CurrentUser = Depends(require_viewer),
    container: AppContainer = Depends(get_container),
):
    """Computed now from stored bars, with the policy the trading loop would apply."""
    if as_of is not None and as_of.tzinfo is None:
        raise HTTPException(422, "as_of must include a timezone")
    when = ensure_utc(as_of) if as_of else None
    result, info = container.regime.compute(when)
    enabled = container.trading.config.regime.enabled
    effective = info["policy"] if enabled else container.regime.current_action(when)
    return json_safe(
        {
            **result.to_dict(),
            **info,
            "as_of": when or container.clock.now(),
            "policy_enabled": enabled,
            "effective_policy": {
                key: effective[key]
                for key in ("allow_new_entries", "exposure_multiplier", "exit_positions")
            },
        }
    )


@router.get("/history")
def history(
    start: date | None = None,
    limit: int = Query(default=250, ge=1, le=2000),
    _: CurrentUser = Depends(require_viewer),
    container: AppContainer = Depends(get_container),
):
    return container.regime.history(start, limit)


@router.post("/record")
def record(
    user: CurrentUser = Depends(require_trader),
    container: AppContainer = Depends(get_container),
):
    return container.regime.record(actor=user.username)
