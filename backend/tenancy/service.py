"""Organization (tenant) management.

Isolation, in layers:

1. Every query filters by ``org_id`` explicitly, after checking the caller's
   membership (or platform-administrator role).
2. On PostgreSQL, row-level security (migration 0011) enforces the same rule in
   the database: ``scope`` sets ``app.org_id`` / ``app.user_id`` /
   ``app.platform_admin`` for the transaction, and the policies hide every
   other tenant's rows even from a buggy query. (A superuser bypasses RLS: the
   application must connect as an ordinary role in production.)
3. Broker credentials are encrypted with a purpose bound to
   (org, broker, environment) and are never returned by any method here; the
   API sees a fingerprint only.

Platform risk limits remain the outer bound: an organization's overrides may
only tighten them.
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from backend.core.clock import Clock
from backend.core.config import LoadedTradingConfig, RiskConfig
from backend.core.enums import Role
from backend.core.provenance import json_safe
from backend.core.vault import Vault, fingerprint
from backend.database.models import (
    BrokerConnection,
    Membership,
    Organization,
    OrgRiskSettings,
    UsageEvent,
    User,
)
from backend.database.repositories.system import AuditRepository
from backend.database.session import Database

ORG_ROLES = ("owner", "admin", "trader", "viewer")
MANAGE = {"owner", "admin"}
SLUG = re.compile(r"^[a-z0-9][a-z0-9-]{1,62}[a-z0-9]$")

# Risk keys an organization may override, and which direction is "tighter".
LOWER_IS_TIGHTER = (
    "max_risk_per_trade_pct",
    "max_portfolio_risk_pct",
    "max_position_pct",
    "max_gross_exposure_pct",
    "max_sector_exposure_pct",
    "max_correlated_exposure_pct",
    "max_daily_loss_pct",
    "max_drawdown_pct",
    "max_open_positions",
    "max_orders_per_day",
    "max_participation_of_adv",
)
HIGHER_IS_TIGHTER = ("min_avg_dollar_volume",)


class TenancyError(Exception):
    pass


class AccessDenied(TenancyError):
    pass


class NotFound(TenancyError):
    pass


def scope(
    s: Session,
    *,
    org_id: int | None = None,
    user_id: int | None = None,
    platform_admin: bool = False,
) -> None:
    """Set the row-level-security context for the current transaction (PostgreSQL)."""
    if s.get_bind().dialect.name != "postgresql":
        return
    for key, value in (
        ("app.org_id", "" if org_id is None else str(org_id)),
        ("app.user_id", "" if user_id is None else str(user_id)),
        ("app.platform_admin", "on" if platform_admin else "off"),
    ):
        s.execute(text("SELECT set_config(:k, :v, true)"), {"k": key, "v": value})


def connection_dict(c: BrokerConnection) -> dict[str, Any]:
    """Public view of a connection: never the key id or the secret."""
    return json_safe(
        {
            "id": c.id,
            "org_id": c.org_id,
            "broker": c.broker,
            "environment": c.environment,
            "status": c.status,
            "key_fingerprint": c.key_fingerprint,
            "created_by": c.created_by,
            "created_at": c.created_at,
            "revoked_at": c.revoked_at,
        }
    )


def org_dict(o: Organization, role: str | None = None) -> dict[str, Any]:
    return json_safe(
        {
            "id": o.id,
            "slug": o.slug,
            "name": o.name,
            "status": o.status,
            "plan": o.plan,
            "subscription_status": o.subscription_status,
            "created_at": o.created_at,
            "your_role": role,
        }
    )


def validate_overrides(base: RiskConfig, overrides: dict[str, Any]) -> RiskConfig:
    """The effective risk config for an organization; raises unless every override
    is at least as strict as the platform limit."""
    allowed = {*LOWER_IS_TIGHTER, *HIGHER_IS_TIGHTER, "require_stop_loss", "allow_short"}
    unknown = set(overrides) - allowed
    if unknown:
        raise TenancyError(f"cannot override: {', '.join(sorted(unknown))}")
    for key, value in overrides.items():
        current = getattr(base, key)
        if key == "require_stop_loss":
            if value is not True:
                raise TenancyError("require_stop_loss can only be true")
            continue
        if key == "allow_short":
            if value is not False:
                raise TenancyError("allow_short can only be false")
            continue
        if isinstance(value, bool) or not isinstance(value, int | float):
            raise TenancyError(f"{key} must be a number")
        if key in LOWER_IS_TIGHTER and value > current:
            raise TenancyError(f"{key} {value} is looser than the platform limit {current}")
        if key in HIGHER_IS_TIGHTER and value < current:
            raise TenancyError(f"{key} {value} is looser than the platform limit {current}")
    try:
        return RiskConfig.model_validate({**base.model_dump(), **overrides})
    except ValueError as exc:
        raise TenancyError(f"inconsistent risk settings: {exc}") from None


class OrganizationService:
    def __init__(self, db: Database, trading: LoadedTradingConfig, clock: Clock, vault: Vault):
        self.db = db
        self.trading = trading
        self.clock = clock
        self.vault = vault

    # -- access ------------------------------------------------------------------------

    @staticmethod
    def _user(s: Session, username: str) -> User:
        user = s.scalar(select(User).where(User.username == username))
        if user is None:
            raise NotFound("user not found")
        return user

    def _access(
        self, s: Session, username: str, role: Role, org_id: int, *, manage: bool = False
    ) -> tuple[Organization, str | None]:
        user = self._user(s, username)
        platform = role is Role.ADMIN
        scope(s, org_id=org_id, user_id=user.id, platform_admin=platform)
        org = s.get(Organization, org_id)
        member = s.scalar(
            select(Membership).where(Membership.org_id == org_id, Membership.user_id == user.id)
        )
        if org is None or (member is None and not platform):
            # Indistinguishable from a missing org: no probing of other tenants.
            raise NotFound("organization not found")
        mrole = member.role if member else None
        if manage and not platform and mrole not in MANAGE:
            raise AccessDenied("requires the owner or admin role in this organization")
        return org, mrole

    # -- organizations -------------------------------------------------------------------

    def create(self, actor: str, role: Role, slug: str, name: str, owner: str) -> dict[str, Any]:
        if role is not Role.ADMIN:
            raise AccessDenied("only a platform administrator creates organizations")
        if not SLUG.fullmatch(slug):
            raise TenancyError("slug: 3-64 lowercase letters, digits or hyphens")
        now = self.clock.now()
        with self.db.session() as s:
            scope(s, platform_admin=True)
            if s.scalar(select(Organization).where(Organization.slug == slug)) is not None:
                raise TenancyError("slug already exists")
            owner_user = self._user(s, owner)
            org = Organization(
                slug=slug,
                name=name.strip()[:128],
                status="active",
                plan="none",
                subscription_status="none",
                created_by=actor,
                created_at=now,
            )
            s.add(org)
            s.flush()
            s.add(Membership(org_id=org.id, user_id=owner_user.id, role="owner", created_at=now))
            AuditRepository(s).record(
                actor, "org.created", now, "organization", org.id, {"slug": slug, "owner": owner}
            )
            return org_dict(org, "owner")

    def list_for(self, username: str, role: Role) -> list[dict[str, Any]]:
        with self.db.session() as s:
            user = self._user(s, username)
            if role is Role.ADMIN:
                scope(s, user_id=user.id, platform_admin=True)
                orgs = list(s.scalars(select(Organization).order_by(Organization.id)))
                mine = {
                    m.org_id: m.role
                    for m in s.scalars(select(Membership).where(Membership.user_id == user.id))
                }
                return [org_dict(o, mine.get(o.id)) for o in orgs]
            scope(s, user_id=user.id)
            rows = s.execute(
                select(Organization, Membership.role)
                .join(Membership, Membership.org_id == Organization.id)
                .where(Membership.user_id == user.id)
                .order_by(Organization.id)
            ).all()
            return [org_dict(o, r) for o, r in rows]

    def get(self, username: str, role: Role, org_id: int) -> dict[str, Any]:
        with self.db.session() as s:
            org, mrole = self._access(s, username, role, org_id)
            return org_dict(org, mrole)

    # -- members -----------------------------------------------------------------------

    def members(self, username: str, role: Role, org_id: int) -> list[dict[str, Any]]:
        with self.db.session() as s:
            self._access(s, username, role, org_id)
            rows = s.execute(
                select(User.username, Membership.role, Membership.created_at)
                .join(User, User.id == Membership.user_id)
                .where(Membership.org_id == org_id)
                .order_by(User.username)
            ).all()
            return [json_safe({"username": u, "role": r, "since": t}) for u, r, t in rows]

    def add_member(
        self, actor: str, role: Role, org_id: int, username: str, member_role: str
    ) -> dict[str, Any]:
        if member_role not in ORG_ROLES:
            raise TenancyError(f"role must be one of {', '.join(ORG_ROLES)}")
        now = self.clock.now()
        with self.db.session() as s:
            _, mrole = self._access(s, actor, role, org_id, manage=True)
            if member_role == "owner" and mrole != "owner" and role is not Role.ADMIN:
                raise AccessDenied("only an owner can add an owner")
            user = self._user(s, username)
            existing = s.scalar(
                select(Membership).where(Membership.org_id == org_id, Membership.user_id == user.id)
            )
            if existing is not None:
                existing.role = member_role
            else:
                s.add(Membership(org_id=org_id, user_id=user.id, role=member_role, created_at=now))
            AuditRepository(s).record(
                actor,
                "org.member_set",
                now,
                "organization",
                org_id,
                {"username": username, "role": member_role},
            )
            return {"username": username, "role": member_role}

    # -- broker connections ------------------------------------------------------------

    @staticmethod
    def _purpose(org_id: int, broker: str, environment: str, part: str) -> str:
        return f"broker:{org_id}:{broker}:{environment}:{part}"

    def connections(self, username: str, role: Role, org_id: int) -> list[dict[str, Any]]:
        with self.db.session() as s:
            self._access(s, username, role, org_id, manage=True)
            rows = s.scalars(
                select(BrokerConnection)
                .where(BrokerConnection.org_id == org_id)
                .order_by(BrokerConnection.id)
            )
            return [connection_dict(c) for c in rows]

    def set_connection(
        self,
        actor: str,
        role: Role,
        org_id: int,
        *,
        broker: str,
        environment: str,
        key_id: str,
        secret: str,
    ) -> dict[str, Any]:
        if broker != "alpaca":
            raise TenancyError("supported brokers: alpaca")
        if environment not in ("paper", "live"):
            raise TenancyError("environment must be paper or live")
        if not (8 <= len(key_id) <= 128 and 8 <= len(secret) <= 256):
            raise TenancyError("key id and secret look malformed")
        now = self.clock.now()
        with self.db.session() as s:
            self._access(s, actor, role, org_id, manage=True)
            row = s.scalar(
                select(BrokerConnection).where(
                    BrokerConnection.org_id == org_id,
                    BrokerConnection.broker == broker,
                    BrokerConnection.environment == environment,
                )
            )
            if row is None:
                row = BrokerConnection(
                    org_id=org_id,
                    broker=broker,
                    environment=environment,
                    created_by=actor,
                    created_at=now,
                )
                s.add(row)
            row.key_id_enc = self.vault.encrypt(
                key_id, self._purpose(org_id, broker, environment, "key_id")
            )
            row.secret_enc = self.vault.encrypt(
                secret, self._purpose(org_id, broker, environment, "secret")
            )
            row.key_fingerprint = fingerprint(key_id)
            row.status, row.revoked_at = "active", None
            s.flush()
            AuditRepository(s).record(
                actor,
                "org.broker_connection_set",
                now,
                "broker_connection",
                row.id,
                {
                    "org_id": org_id,
                    "broker": broker,
                    "environment": environment,
                    "key_fingerprint": row.key_fingerprint,
                },
            )
            return connection_dict(row)

    def revoke_connection(
        self, actor: str, role: Role, org_id: int, connection_id: int
    ) -> dict[str, Any]:
        now = self.clock.now()
        with self.db.session() as s:
            self._access(s, actor, role, org_id, manage=True)
            row = s.get(BrokerConnection, connection_id)
            if row is None or row.org_id != org_id:
                raise NotFound("connection not found")
            row.key_id_enc = row.secret_enc = None
            row.status, row.revoked_at = "revoked", now
            AuditRepository(s).record(
                actor,
                "org.broker_connection_revoked",
                now,
                "broker_connection",
                row.id,
                {"org_id": org_id},
            )
            return connection_dict(row)

    def broker_credentials(self, org_id: int, environment: str) -> tuple[str, str] | None:
        """Decrypted credentials for the backend's broker adapter only. Never call
        from an API handler; never log the result."""
        with self.db.session() as s:
            scope(s, org_id=org_id)
            row = s.scalar(
                select(BrokerConnection).where(
                    BrokerConnection.org_id == org_id,
                    BrokerConnection.broker == "alpaca",
                    BrokerConnection.environment == environment,
                    BrokerConnection.status == "active",
                )
            )
            if row is None or row.key_id_enc is None or row.secret_enc is None:
                return None
            return (
                self.vault.decrypt(
                    row.key_id_enc, self._purpose(org_id, "alpaca", environment, "key_id")
                ),
                self.vault.decrypt(
                    row.secret_enc, self._purpose(org_id, "alpaca", environment, "secret")
                ),
            )

    # -- risk settings -----------------------------------------------------------------

    def risk(self, username: str, role: Role, org_id: int) -> dict[str, Any]:
        base = self.trading.config.risk
        with self.db.session() as s:
            self._access(s, username, role, org_id)
            row = s.get(OrgRiskSettings, org_id)
            overrides = dict(row.overrides) if row else {}
        effective = validate_overrides(base, overrides)
        return json_safe(
            {"org_id": org_id, "overrides": overrides, "effective": effective.model_dump()}
        )

    def set_risk(
        self, actor: str, role: Role, org_id: int, overrides: dict[str, Any]
    ) -> dict[str, Any]:
        validate_overrides(self.trading.config.risk, overrides)
        now = self.clock.now()
        with self.db.session() as s:
            self._access(s, actor, role, org_id, manage=True)
            row = s.get(OrgRiskSettings, org_id)
            before = dict(row.overrides) if row else {}
            if row is None:
                row = OrgRiskSettings(org_id=org_id, updated_by=actor, updated_at=now)
                s.add(row)
            row.overrides, row.updated_by, row.updated_at = overrides, actor, now
            AuditRepository(s).record(
                actor,
                "org.risk_settings_set",
                now,
                "organization",
                org_id,
                {"before": before, "after": overrides},
            )
        return self.risk(actor, role, org_id)

    # -- usage -------------------------------------------------------------------------

    def record_usage(self, org_id: int, kind: str, actor: str, quantity: int = 1) -> None:
        with self.db.session() as s:
            scope(s, org_id=org_id)
            s.add(
                UsageEvent(
                    org_id=org_id,
                    kind=kind[:32],
                    quantity=quantity,
                    actor=actor,
                    ts=self.clock.now(),
                )
            )

    def usage(
        self, username: str, role: Role, org_id: int, since: datetime | None = None
    ) -> dict[str, Any]:
        with self.db.session() as s:
            self._access(s, username, role, org_id, manage=True)
            q = select(UsageEvent).where(UsageEvent.org_id == org_id)
            if since is not None:
                q = q.where(UsageEvent.ts >= since)
            totals: dict[str, int] = {}
            for e in s.scalars(q):
                totals[e.kind] = totals.get(e.kind, 0) + e.quantity
            return {"org_id": org_id, "since": since, "totals": totals}
