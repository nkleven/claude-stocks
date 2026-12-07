"""Organizations (tenants): membership, broker connections, risk overrides, usage.

Broker secrets are write-only: no response contains a key id or secret, only a
fingerprint. Another organization's resources answer 404, never 403, so their
existence cannot be probed.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from backend.api.deps import CurrentUser, get_container, get_current_user, require_admin
from backend.container import AppContainer
from backend.tenancy.service import AccessDenied, NotFound, TenancyError

router = APIRouter(prefix="/api/v1/orgs", tags=["organizations"])


class OrgCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    slug: str = Field(min_length=3, max_length=64)
    name: str = Field(min_length=1, max_length=128)
    owner: str = Field(min_length=1, max_length=64)


class MemberSet(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: str = Field(min_length=1, max_length=64)
    role: Literal["owner", "admin", "trader", "viewer"]


class ConnectionSet(BaseModel):
    model_config = ConfigDict(extra="forbid")
    broker: Literal["alpaca"] = "alpaca"
    environment: Literal["paper", "live"]
    key_id: SecretStr
    secret: SecretStr


class RiskOverrides(BaseModel):
    model_config = ConfigDict(extra="forbid")
    overrides: dict[str, Any]


def _call(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except NotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from None
    except AccessDenied as exc:
        raise HTTPException(status.HTTP_403_FORBIDDEN, str(exc)) from None
    except TenancyError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from None


@router.post("", status_code=status.HTTP_201_CREATED)
def create_org(
    body: OrgCreate,
    user: CurrentUser = Depends(require_admin),
    c: AppContainer = Depends(get_container),
):
    return _call(c.orgs.create, user.username, user.role, body.slug, body.name, body.owner)


@router.get("")
def list_orgs(
    user: CurrentUser = Depends(get_current_user), c: AppContainer = Depends(get_container)
):
    return _call(c.orgs.list_for, user.username, user.role)


@router.get("/{org_id}")
def get_org(
    org_id: int,
    user: CurrentUser = Depends(get_current_user),
    c: AppContainer = Depends(get_container),
):
    return _call(c.orgs.get, user.username, user.role, org_id)


@router.get("/{org_id}/members")
def members(
    org_id: int,
    user: CurrentUser = Depends(get_current_user),
    c: AppContainer = Depends(get_container),
):
    return _call(c.orgs.members, user.username, user.role, org_id)


@router.put("/{org_id}/members")
def set_member(
    org_id: int,
    body: MemberSet,
    user: CurrentUser = Depends(get_current_user),
    c: AppContainer = Depends(get_container),
):
    return _call(c.orgs.add_member, user.username, user.role, org_id, body.username, body.role)


@router.get("/{org_id}/broker-connections")
def connections(
    org_id: int,
    user: CurrentUser = Depends(get_current_user),
    c: AppContainer = Depends(get_container),
):
    return _call(c.orgs.connections, user.username, user.role, org_id)


@router.put("/{org_id}/broker-connections")
def set_connection(
    org_id: int,
    body: ConnectionSet,
    user: CurrentUser = Depends(get_current_user),
    c: AppContainer = Depends(get_container),
):
    """Store (or replace) the organization's credentials for one environment.
    Live credentials are stored separately from paper ones and stay unusable
    until live trading is authorized through the live gate."""
    return _call(
        c.orgs.set_connection,
        user.username,
        user.role,
        org_id,
        broker=body.broker,
        environment=body.environment,
        key_id=body.key_id.get_secret_value(),
        secret=body.secret.get_secret_value(),
    )


@router.delete("/{org_id}/broker-connections/{connection_id}")
def revoke_connection(
    org_id: int,
    connection_id: int,
    user: CurrentUser = Depends(get_current_user),
    c: AppContainer = Depends(get_container),
):
    return _call(c.orgs.revoke_connection, user.username, user.role, org_id, connection_id)


@router.get("/{org_id}/risk")
def risk(
    org_id: int,
    user: CurrentUser = Depends(get_current_user),
    c: AppContainer = Depends(get_container),
):
    return _call(c.orgs.risk, user.username, user.role, org_id)


@router.put("/{org_id}/risk")
def set_risk(
    org_id: int,
    body: RiskOverrides,
    user: CurrentUser = Depends(get_current_user),
    c: AppContainer = Depends(get_container),
):
    """Overrides may only tighten the platform limits."""
    return _call(c.orgs.set_risk, user.username, user.role, org_id, body.overrides)


@router.get("/{org_id}/usage")
def usage(
    org_id: int,
    since: datetime | None = None,
    user: CurrentUser = Depends(get_current_user),
    c: AppContainer = Depends(get_container),
):
    return _call(c.orgs.usage, user.username, user.role, org_id, since)
