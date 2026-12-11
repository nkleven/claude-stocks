"""First-run paper setup: non-secret progress and administrator-owned vault connections."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError

from backend.api.deps import (
    CurrentUser,
    get_container,
    get_user_pending_password_change,
    require_admin,
)
from backend.container import AppContainer
from backend.core.config import Settings
from backend.core.credentials import PlatformCredentials
from backend.core.enums import TradingMode
from backend.core.errors import ConfigurationError, PaperAccountNotFlatError, RiskControlStateError
from backend.core.setup import SetupProgressService, SetupSection
from backend.execution.paper_flatten import PaperAccountFlattener
from backend.execution.provider_validation import provider_context, validate_provider
from backend.execution.setup_connection import PaperSetupConnection
from backend.execution.setup_review import PaperSetupReview

router = APIRouter(prefix="/api/v1/setup", tags=["paper setup"])


class Reason(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    reason: str = Field(min_length=3, max_length=500)


class StepRequest(Reason):
    expected_version: int = Field(ge=0)
    skipped: bool = False


class ConnectionRequest(Reason):
    broker: Literal["alpaca", "simulated"]
    key_id: SecretStr = Field(default=SecretStr(""), max_length=4096)
    secret_key: SecretStr = Field(default=SecretStr(""), max_length=4096)
    expected_credential_version: int = Field(ge=0)
    expected_setup_version: int = Field(ge=0)
    expected_runs: dict[str, int] = Field(max_length=16)
    confirmation: str = Field(max_length=64)


class FlattenRequest(Reason):
    key_id: SecretStr = Field(max_length=4096)
    secret_key: SecretStr = Field(max_length=4096)
    state_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    confirmation: str = Field(max_length=64)


class StartRequest(Reason):
    expected_version: int = Field(ge=0)
    expected_config_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    expected_credentials: dict[str, int] = Field(max_length=32)
    expected_paper_run_id: int = Field(gt=0)


class ProviderRequest(Reason):
    expected_version: int = Field(ge=0)
    api_key: SecretStr = Field(default=SecretStr(""), max_length=4096)
    key_id: SecretStr = Field(default=SecretStr(""), max_length=4096)
    secret_key: SecretStr = Field(default=SecretStr(""), max_length=4096)
    clear: bool = False


class EmailRequest(Reason):
    expected_version: int = Field(ge=0)
    host: str = Field(min_length=1, max_length=253)
    port: int = Field(ge=1, le=65535)
    security: Literal["starttls", "ssl", "none"] = "starttls"
    username: SecretStr = Field(default=SecretStr(""), max_length=4096)
    password: SecretStr = Field(default=SecretStr(""), max_length=4096)
    from_address: str = Field(min_length=3, max_length=256)
    to: list[str] = Field(min_length=1, max_length=20)


def _call(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    try:
        return fn(*args, **kwargs)
    except PaperAccountNotFlatError as exc:
        raise HTTPException(
            409,
            {"code": "paper_account_not_flat", "message": str(exc), "account": exc.summary},
        ) from None
    except RiskControlStateError as exc:
        raise HTTPException(409, str(exc)) from None
    except (ConfigurationError, ValueError) as exc:
        raise HTTPException(422, str(exc)) from None


def _credentials(c: AppContainer) -> PlatformCredentials:
    if c.settings.trading_mode is not TradingMode.PAPER:
        raise HTTPException(403, "Connection changes are paper-only; live mode is refused.")
    return PlatformCredentials(c.db, c.vault, c.clock, "paper")


@router.get("")
def setup_status(
    request: Request,
    user: CurrentUser = Depends(get_user_pending_password_change),
    c: AppContainer = Depends(get_container),
):
    return _call(
        PaperSetupReview(c, request.app.state.paper_runtime.settings).status, user.username
    )


@router.post("/steps/{section}")
def acknowledge_step(
    section: SetupSection,
    body: StepRequest,
    user: CurrentUser = Depends(require_admin),
    c: AppContainer = Depends(get_container),
):
    return _call(
        SetupProgressService(c.db, c.clock, c.settings.trading_mode.value).acknowledge,
        section,
        expected_version=body.expected_version,
        skipped=body.skipped,
        actor=user.username,
        reason=body.reason,
    )


@router.post("/connection")
def connect_paper(
    body: ConnectionRequest,
    user: CurrentUser = Depends(require_admin),
    c: AppContainer = Depends(get_container),
):
    return _call(
        PaperSetupConnection(c).connect,
        body.broker,
        key_id=body.key_id.get_secret_value(),
        secret_key=body.secret_key.get_secret_value(),
        expected_credential_version=body.expected_credential_version,
        expected_setup_version=body.expected_setup_version,
        expected_runs=body.expected_runs,
        actor=user.username,
        reason=body.reason,
        confirmation=body.confirmation,
    )


@router.post("/connection/flatten")
def flatten_paper_account(
    body: FlattenRequest,
    user: CurrentUser = Depends(require_admin),
    c: AppContainer = Depends(get_container),
):
    return _call(
        PaperAccountFlattener(c).flatten,
        key_id=body.key_id.get_secret_value(),
        secret_key=body.secret_key.get_secret_value(),
        expected_state_digest=body.state_digest,
        actor=user.username,
        reason=body.reason,
        confirmation=body.confirmation,
    )


@router.post("/providers/{name}")
def save_provider(
    name: Literal["alpaca", "polygon", "finnhub", "alpha_vantage"],
    body: ProviderRequest,
    user: CurrentUser = Depends(require_admin),
    c: AppContainer = Depends(get_container),
):
    store = _credentials(c)
    values = (
        {"key_id": body.key_id.get_secret_value(), "secret_key": body.secret_key.get_secret_value()}
        if name == "alpaca"
        else {"api_key": body.api_key.get_secret_value()}
    )
    if not body.clear and any(not value.strip() for value in values.values()):
        raise HTTPException(422, "Enter all required provider keys before saving.")
    if not body.clear:
        values["verified_capability"] = validate_provider(name, values, c.settings, c.clock.now())
        values["verification_context"] = provider_context(name, c.settings)
    version = _call(
        store.save,
        f"provider.{name}",
        None if body.clear else values,
        expected_version=body.expected_version,
        actor=user.username,
        reason=body.reason,
    )
    return {"version": version, "configured": not body.clear, "validated_online": not body.clear}


@router.post("/llm/anthropic")
def save_claude_key(
    body: ProviderRequest,
    user: CurrentUser = Depends(require_admin),
    c: AppContainer = Depends(get_container),
):
    """Save (or clear) the Claude API key used by the paper-only claude_trader
    strategy, encrypted in the vault like provider keys. It is not tested online
    here; the first decision step reports a bad key as an API error (HOLD)."""
    store = _credentials(c)
    key = body.api_key.get_secret_value().strip()
    if not body.clear and not key:
        raise HTTPException(422, "Enter the Claude API key before saving.")
    version = _call(
        store.save,
        "llm.anthropic",
        None if body.clear else {"api_key": key},
        expected_version=body.expected_version,
        actor=user.username,
        reason=body.reason,
    )
    return {"version": version, "configured": not body.clear, "validated_online": False}


@router.post("/email")
def save_email(
    body: EmailRequest,
    user: CurrentUser = Depends(require_admin),
    c: AppContainer = Depends(get_container),
):
    store = _credentials(c)
    try:
        checked = Settings.model_validate(
            {
                **c.settings.model_dump(),
                "smtp_host": body.host.strip(),
                "smtp_port": body.port,
                "smtp_security": body.security,
                "smtp_from": body.from_address.strip(),
                "notify_email_to": [address.strip() for address in body.to],
                "smtp_username": body.username if body.username.get_secret_value() else None,
                "smtp_password": body.password if body.password.get_secret_value() else None,
            }
        )
    except ValidationError:
        raise HTTPException(
            422,
            "Check the SMTP host, port, sender and recipient addresses. Set both username and "
            "password, or neither. Use TLS unless the relay is on localhost.",
        ) from None
    if not checked.smtp_host or not checked.smtp_from or not checked.notify_email_to:
        raise HTTPException(422, "Enter an SMTP host, sender and at least one recipient.")
    values = {
        "host": checked.smtp_host,
        "port": str(checked.smtp_port),
        "security": checked.smtp_security,
        "from": checked.smtp_from,
        "to": ",".join(checked.notify_email_to),
    }
    if checked.smtp_username is not None and checked.smtp_password is not None:
        values.update(
            username=checked.smtp_username.get_secret_value(),
            password=checked.smtp_password.get_secret_value(),
        )
    version = _call(
        store.save,
        "notifications.email",
        values,
        expected_version=body.expected_version,
        actor=user.username,
        reason=body.reason,
    )
    return {"version": version, "configured": True, "test_sent": False}


@router.post("/start")
def start_autopilot(
    body: StartRequest,
    request: Request,
    user: CurrentUser = Depends(require_admin),
    c: AppContainer = Depends(get_container),
):
    return _call(
        PaperSetupReview(c, request.app.state.paper_runtime.settings).start,
        **body.model_dump(),
        actor=user.username,
        mfa_verified=user.mfa,
    )
