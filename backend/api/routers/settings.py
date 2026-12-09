"""Audited, versioned paper settings with optimistic diff review."""

from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from backend.api.deps import CurrentUser, get_container, require_admin, require_viewer
from backend.container import AppContainer
from backend.core.errors import ConfigurationError, RiskControlStateError
from backend.settings import PaperSettings

router = APIRouter(prefix="/api/v1/settings", tags=["paper settings"])


class PreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    expected_version: int = Field(ge=0)
    patch: dict[str, Any] = Field(default_factory=dict)


class SaveRequest(PreviewRequest):
    reason: str = Field(min_length=3, max_length=500)
    resume_benched: list[str] = Field(default_factory=list, max_length=32)


class ReasonRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    expected_version: int = Field(ge=0)
    reason: str = Field(min_length=3, max_length=500)


def _service(request: Request) -> PaperSettings:
    return request.app.state.paper_runtime.settings


def _paper(service: PaperSettings) -> None:
    if service.mode != "paper":
        raise HTTPException(403, "Settings changes are paper-only; live mode is refused.")


def _validated(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except (ConfigurationError, RiskControlStateError, ValueError) as exc:
        raise HTTPException(422, str(exc)) from None


@router.get("")
def current_settings(
    request: Request,
    _: CurrentUser = Depends(require_viewer),
    _c: AppContainer = Depends(get_container),
):
    return {**_service(request).inspect(), "apply_error": request.app.state.paper_runtime.failure}


@router.get("/versions")
def settings_history(
    request: Request,
    limit: int = Query(100, ge=1, le=500),
    _: CurrentUser = Depends(require_viewer),
    _c: AppContainer = Depends(get_container),
):
    return _service(request).history(limit)


@router.get("/profiles")
def risk_profiles(
    request: Request,
    _: CurrentUser = Depends(require_viewer),
    _c: AppContainer = Depends(get_container),
):
    return _service(request).profiles()


@router.post("/preview")
def preview_settings(
    body: PreviewRequest,
    request: Request,
    _: CurrentUser = Depends(require_admin),
    _c: AppContainer = Depends(get_container),
):
    return _validated(_service(request).preview, body.patch, body.expected_version)


@router.post("")
def save_settings(
    body: SaveRequest,
    request: Request,
    user: CurrentUser = Depends(require_admin),
    _c: AppContainer = Depends(get_container),
):
    service = _service(request)
    _paper(service)
    return _validated(
        service.save,
        body.patch,
        body.expected_version,
        user.username,
        body.reason,
        resume_benched=tuple(body.resume_benched),
    )


@router.post("/profiles/{name}")
def apply_profile(
    body: ReasonRequest,
    request: Request,
    name: Literal["conservative", "balanced", "active"],
    user: CurrentUser = Depends(require_admin),
    _c: AppContainer = Depends(get_container),
):
    service = _service(request)
    _paper(service)
    profile = next(p for p in service.profiles() if p["name"] == name)
    return _validated(
        service.save,
        {"risk": profile["risk"]},
        body.expected_version,
        user.username,
        body.reason,
    )


@router.post("/rollback/{version}")
def rollback_settings(
    body: ReasonRequest,
    request: Request,
    version: int = Path(ge=0),
    user: CurrentUser = Depends(require_admin),
    _c: AppContainer = Depends(get_container),
):
    service = _service(request)
    _paper(service)
    return _validated(service.rollback, version, body.expected_version, user.username, body.reason)


@router.post("/rollback/{version}/preview")
def preview_rollback(
    body: PreviewRequest,
    request: Request,
    version: int = Path(ge=0),
    _: CurrentUser = Depends(require_admin),
    _c: AppContainer = Depends(get_container),
):
    return _validated(_service(request).preview_rollback, version, body.expected_version)
