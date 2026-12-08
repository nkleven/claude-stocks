"""Reasoned user administration revokes sessions and cannot remove its last admin."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from sqlalchemy import select

from backend.core.enums import TradingMode
from backend.database.models import AuditEvent, User
from tests.api.conftest import token

PATH = "/api/v1/users"


def test_role_change_requires_admin_a_reason_and_revokes_existing_sessions(client, container):
    admin, viewer = token(client, "admin"), token(client, "viewer")
    body = {"role": "trader", "reason": "Allow paper operation after operator training."}
    assert client.post(PATH + "/viewer/role", headers=viewer, json=body).status_code == 403
    assert (
        client.post(
            PATH + "/viewer/role",
            headers=admin,
            json={**body, "reason": "   "},
        ).status_code
        == 422
    )
    response = client.post(PATH + "/viewer/role", headers=admin, json=body)
    assert response.status_code == 200 and response.json()["role"] == "trader"
    assert client.get("/api/v1/auth/me", headers=viewer).status_code == 401
    with container.db.session() as s:
        event = s.scalar(select(AuditEvent).where(AuditEvent.action == "user.role_changed"))
        assert event.actor == "admin"
        assert event.details == {
            "from": "viewer",
            "to": "trader",
            "reason": body["reason"],
        }


def test_self_demotion_and_live_role_changes_are_refused(client, container):
    admin = token(client, "admin")
    body = {"role": "viewer", "reason": "Review role-change refusal."}
    assert client.post(PATH + "/admin/role", headers=admin, json=body).status_code == 409
    container.settings = container.settings.model_copy(update={"trading_mode": TradingMode.LIVE})
    assert client.post(PATH + "/trader/role", headers=admin, json=body).status_code == 409
    with container.db.session() as s:
        assert s.scalar(select(User.role).where(User.username == "admin")) == "admin"


def test_invitation_and_unlock_keep_reasons_and_one_time_password_policy(client, container):
    admin = token(client, "admin")
    body = {
        "username": "new-operator",
        "password": "New-Operator-Passw0rd!",
        "role": "viewer",
        "reason": "Invite a read-only paper observer.",
        "must_change_password": True,
    }
    response = client.post(PATH, headers=admin, json=body)
    assert response.status_code == 201, response.text
    assert response.json()["must_change_password"]
    assert body["password"] not in response.text
    reason = "The operator confirmed the failed sign-in attempts."
    assert (
        client.post(
            PATH + "/new-operator/unlock",
            headers=admin,
            json={"reason": reason},
        ).status_code
        == 200
    )
    with container.db.session() as s:
        created = s.scalar(select(AuditEvent).where(AuditEvent.action == "user.created"))
        unlocked = s.scalar(select(AuditEvent).where(AuditEvent.action == "user.unlocked"))
        assert created.details["reason"] == body["reason"]
        assert unlocked.details["reason"] == reason


def test_concurrent_admin_demotions_recheck_authority_after_lock(client, container, monkeypatch):
    if container.db.engine.dialect.name != "postgresql":
        pytest.skip("This regression requires PostgreSQL row locks.")
    from backend.api import deps

    admin = token(client, "admin")
    assert (
        client.post(
            PATH,
            headers=admin,
            json={
                "username": "second-admin",
                "password": "Other-Admin-Passw0rd!",
                "role": "admin",
                "reason": "Exercise concurrent administrator changes.",
            },
        ).status_code
        == 201
    )
    response = client.post(
        "/api/v1/auth/token",
        data={"username": "second-admin", "password": "Other-Admin-Passw0rd!"},
    )
    assert response.status_code == 200
    other = {"Authorization": f"Bearer {response.json()['access_token']}"}
    barrier, authenticate = Barrier(2, timeout=10), deps._authenticate

    def synchronized(*args, **kwargs):
        user = authenticate(*args, **kwargs)
        barrier.wait()
        return user

    monkeypatch.setattr(deps, "_authenticate", synchronized)

    def demote(target, headers):
        return client.post(
            f"{PATH}/{target}/role",
            headers=headers,
            json={"role": "viewer", "reason": "Concurrent authority regression."},
        ).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(demote, "second-admin", admin)
        second = pool.submit(demote, "admin", other)
        assert sorted([first.result(timeout=15), second.result(timeout=15)]) == [200, 403]
    with container.db.session() as s:
        assert (
            len(list(s.scalars(select(User).where(User.role == "admin", User.is_active.is_(True)))))
            == 1
        )
