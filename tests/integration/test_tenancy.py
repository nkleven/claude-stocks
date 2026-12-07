"""Organizations: isolation between tenants, encrypted broker credentials,
tighten-only risk overrides, and PostgreSQL row-level security."""

from __future__ import annotations

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import select, text

from backend.core.clock import FixedClock
from backend.core.enums import Role
from backend.core.security import hash_password
from backend.core.vault import Vault
from backend.database.models import BrokerConnection
from backend.database.repositories.system import UserRepository
from backend.tenancy.service import (
    AccessDenied,
    NotFound,
    OrganizationService,
    TenancyError,
    scope,
)
from tests.fixtures.trading import NOW

KEY_A, SECRET_A = "PAPERKEYAAAA1111", "paper-secret-aaaaaaaa"
KEY_B, SECRET_B = "PAPERKEYBBBB2222", "paper-secret-bbbbbbbb"


@pytest.fixture
def svc(db, loaded):
    with db.session() as s:
        users = UserRepository(s)
        users.create("root", hash_password("Root-Passw0rd!x"), Role.ADMIN, NOW)
        for name in ("alice", "bob", "carol"):
            users.create(name, hash_password("User-Passw0rd!x"), Role.VIEWER, NOW)
    service = OrganizationService(
        db, loaded, FixedClock(NOW), Vault([Fernet.generate_key().decode()])
    )
    a = service.create("root", Role.ADMIN, "acme", "Acme", "alice")
    b = service.create("root", Role.ADMIN, "bravo", "Bravo", "bob")
    service.add_member("alice", Role.VIEWER, a["id"], "carol", "viewer")
    service.set_connection(
        "alice",
        Role.VIEWER,
        a["id"],
        broker="alpaca",
        environment="paper",
        key_id=KEY_A,
        secret=SECRET_A,
    )
    service.set_connection(
        "bob",
        Role.VIEWER,
        b["id"],
        broker="alpaca",
        environment="paper",
        key_id=KEY_B,
        secret=SECRET_B,
    )
    service.ids = (a["id"], b["id"])
    return service


def test_only_platform_admins_create_organizations(svc):
    with pytest.raises(AccessDenied):
        svc.create("alice", Role.VIEWER, "mine", "Mine", "alice")
    with pytest.raises(TenancyError):
        svc.create("root", Role.ADMIN, "Bad Slug!", "x", "alice")


def test_tenants_cannot_see_or_touch_each_other(svc):
    _, b = svc.ids
    assert [o["slug"] for o in svc.list_for("alice", Role.VIEWER)] == ["acme"]
    assert [o["slug"] for o in svc.list_for("bob", Role.VIEWER)] == ["bravo"]
    for call in (
        lambda: svc.get("alice", Role.VIEWER, b),
        lambda: svc.members("alice", Role.VIEWER, b),
        lambda: svc.connections("alice", Role.VIEWER, b),
        lambda: svc.risk("alice", Role.VIEWER, b),
        lambda: svc.set_connection(
            "alice",
            Role.VIEWER,
            b,
            broker="alpaca",
            environment="paper",
            key_id="X" * 10,
            secret="Y" * 10,
        ),
        lambda: svc.revoke_connection("alice", Role.VIEWER, b, 2),
    ):
        with pytest.raises(NotFound):  # 404, not 403: no probing
            call()
    assert len(svc.list_for("root", Role.ADMIN)) == 2


def test_members_without_a_manager_role_cannot_manage(svc):
    a, _ = svc.ids
    assert svc.get("carol", Role.VIEWER, a)["your_role"] == "viewer"
    with pytest.raises(AccessDenied):
        svc.connections("carol", Role.VIEWER, a)
    with pytest.raises(AccessDenied):
        svc.add_member("carol", Role.VIEWER, a, "bob", "admin")


def test_credentials_are_encrypted_write_only_and_separated(svc, db):
    a, b = svc.ids
    listed = svc.connections("alice", Role.VIEWER, a)
    assert listed[0]["key_fingerprint"] and "key_id" not in listed[0]
    assert KEY_A not in str(listed) and SECRET_A not in str(listed)
    with db.session() as s:
        scope(s, platform_admin=True)
        rows = list(s.scalars(select(BrokerConnection)))
        assert all(
            KEY_A not in (r.key_id_enc or "") and SECRET_A not in (r.secret_enc or "") for r in rows
        )
        # A ciphertext copied to another tenant's row does not decrypt there.
        ra = next(r for r in rows if r.org_id == a)
        rb = next(r for r in rows if r.org_id == b)
        rb.secret_enc = ra.secret_enc
    assert svc.broker_credentials(a, "paper") == (KEY_A, SECRET_A)
    from backend.core.vault import VaultError

    with pytest.raises(VaultError):
        svc.broker_credentials(b, "paper")
    assert svc.broker_credentials(a, "live") is None  # paper keys never serve live
    conn_id = listed[0]["id"]
    revoked = svc.revoke_connection("alice", Role.VIEWER, a, conn_id)
    assert revoked["status"] == "revoked" and svc.broker_credentials(a, "paper") is None


def test_risk_overrides_can_only_tighten(svc, loaded):
    a, _ = svc.ids
    base = loaded.config.risk
    out = svc.set_risk(
        "alice", Role.VIEWER, a, {"max_open_positions": 3, "max_risk_per_trade_pct": 0.0025}
    )
    assert out["effective"]["max_open_positions"] == 3
    assert out["effective"]["max_drawdown_pct"] == base.max_drawdown_pct
    for bad in (
        {"max_open_positions": base.max_open_positions + 1},
        {"max_daily_loss_pct": base.max_daily_loss_pct * 2},
        {"min_avg_dollar_volume": 1},
        {"allow_short": True},
        {"approval_ttl_seconds": 1},
        {"max_open_positions": "3"},
    ):
        with pytest.raises(TenancyError):
            svc.set_risk("alice", Role.VIEWER, a, bad)


def test_usage_is_per_organization(svc):
    a, b = svc.ids
    svc.record_usage(a, "scanner_run", "alice")
    svc.record_usage(a, "scanner_run", "alice", 2)
    svc.record_usage(b, "backtest", "bob")
    assert svc.usage("alice", Role.VIEWER, a)["totals"] == {"scanner_run": 3}
    assert svc.usage("bob", Role.VIEWER, b)["totals"] == {"backtest": 1}


def test_row_level_security_hides_other_tenants_in_the_database(svc, db):
    if db.engine.dialect.name != "postgresql":
        pytest.skip("row-level security is a PostgreSQL feature")
    a, b = svc.ids
    role = "ats_rls_test"
    with db.engine.begin() as conn:
        conn.exec_driver_sql(
            f"DO $$ BEGIN CREATE ROLE {role} NOLOGIN; EXCEPTION WHEN duplicate_object "
            "THEN NULL; END $$"
        )
        conn.exec_driver_sql(
            f"GRANT SELECT, INSERT, UPDATE ON ALL TABLES IN SCHEMA public TO {role}"
        )
        conn.exec_driver_sql(f"GRANT USAGE ON ALL SEQUENCES IN SCHEMA public TO {role}")
    with db.engine.connect() as conn:
        tx = conn.begin()
        conn.exec_driver_sql(f"SET LOCAL ROLE {role}")
        # No tenant context: nothing at all.
        assert conn.execute(text("SELECT count(*) FROM broker_connections")).scalar() == 0
        conn.execute(text("SELECT set_config('app.org_id', :v, true)"), {"v": str(a)})
        rows = conn.execute(text("SELECT org_id FROM broker_connections")).scalars().all()
        assert rows == [a]
        orgs = conn.execute(text("SELECT id FROM organizations")).scalars().all()
        assert orgs == [a]
        # Writing a row for another tenant is refused by the policy.
        with pytest.raises(Exception, match="row-level security"):
            conn.execute(
                text(
                    "INSERT INTO usage_events (org_id, kind, quantity, actor, ts) "
                    "VALUES (:o, 'x', 1, 'evil', now())"
                ),
                {"o": b},
            )
        tx.rollback()
