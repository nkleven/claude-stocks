"""The bootstrap administrator: created only on an empty database, with the
documented default password, and limited to a password change until it has one
of its own."""

from __future__ import annotations

import pytest

from backend.core.security import DEFAULT_ADMIN_PASSWORD, DEFAULT_ADMIN_USERNAME
from backend.database.bootstrap import ensure_default_admin
from backend.database.models import User
from backend.database.repositories.system import UserRepository

NEW_PASSWORD = "My-Own-Passw0rd!"


@pytest.fixture
def fresh(container):
    """The API container with no users, then the bootstrap admin."""
    with container.db.session() as s:
        s.query(User).delete()
    assert ensure_default_admin(container.db, container.clock) is True
    return container


def _login(client, password=DEFAULT_ADMIN_PASSWORD):
    return client.post(
        "/api/v1/auth/token", data={"username": DEFAULT_ADMIN_USERNAME, "password": password}
    )


def _bearer(response):
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


def test_bootstrap_only_on_an_empty_database(container):
    # The fixture container already has users: nothing is created or changed.
    with container.db.session() as s:
        before = UserRepository(s).get("admin").password_hash
    assert ensure_default_admin(container.db, container.clock) is False
    with container.db.session() as s:
        assert UserRepository(s).get("admin").password_hash == before


def test_default_admin_must_change_password_first(fresh, client):
    r = _login(client)
    assert r.status_code == 200
    assert r.json()["password_change_required"] is True
    headers = _bearer(r)

    # Everything but the password change, /auth/me and logout is refused.
    r = client.get("/api/v1/users", headers=headers)
    assert r.status_code == 403 and r.json()["detail"] == "password_change_required"
    assert client.get("/api/v1/system/status", headers=headers).status_code == 403
    me = client.get("/api/v1/auth/me", headers=headers)
    assert me.status_code == 200 and me.json()["must_change_password"] is True

    r = client.post(
        "/api/v1/auth/password",
        headers=headers,
        json={"current_password": DEFAULT_ADMIN_PASSWORD, "new_password": NEW_PASSWORD},
    )
    assert r.status_code == 200, r.text
    assert r.json()["password_change_required"] is False
    new_headers = _bearer(r)

    # The old token is revoked; the new one has full admin access.
    assert client.get("/api/v1/auth/me", headers=headers).status_code == 401
    assert client.get("/api/v1/users", headers=new_headers).status_code == 200
    # The default password no longer works; the new one does, without the flag.
    assert _login(client).status_code == 401
    r = _login(client, NEW_PASSWORD)
    assert r.status_code == 200 and r.json()["password_change_required"] is False


@pytest.mark.parametrize(
    ("new", "message"),
    [
        (DEFAULT_ADMIN_PASSWORD, "must differ"),
        ("short-A1!", None),  # schema minimum length
        ("alllowercaseletters", "three of"),
    ],
)
def test_weak_or_unchanged_passwords_are_refused(fresh, client, new, message):
    headers = _bearer(_login(client))
    r = client.post(
        "/api/v1/auth/password",
        headers=headers,
        json={"current_password": DEFAULT_ADMIN_PASSWORD, "new_password": new},
    )
    assert r.status_code == 422
    if message:
        assert message in r.json()["detail"]
    assert client.get("/api/v1/users", headers=headers).status_code == 403


def test_default_password_cannot_be_chosen_by_another_user(client):
    from tests.api.conftest import PASSWORDS, token

    r = client.post(
        "/api/v1/auth/password",
        headers=token(client, "viewer"),
        json={"current_password": PASSWORDS["viewer"], "new_password": DEFAULT_ADMIN_PASSWORD},
    )
    assert r.status_code == 422 and "default" in r.json()["detail"]


def test_wrong_current_password_counts_as_a_failure(fresh, client):
    headers = _bearer(_login(client))
    r = client.post(
        "/api/v1/auth/password",
        headers=headers,
        json={"current_password": "wrong-Passw0rd!", "new_password": NEW_PASSWORD},
    )
    assert r.status_code == 400
    with fresh.db.session() as s:
        assert UserRepository(s).get(DEFAULT_ADMIN_USERNAME).failed_login_count == 1
