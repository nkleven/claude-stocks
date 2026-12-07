"""MFA enrolment, MFA login, admin-MFA enforcement and token revocation."""

from __future__ import annotations

from datetime import timedelta

from backend.core import totp
from backend.database.repositories.system import UserRepository
from tests.api.conftest import PASSWORDS, token


def _login(client, user, otp=None):
    data = {"username": user, "password": PASSWORDS[user]}
    if otp is not None:
        data["otp"] = otp
    return client.post("/api/v1/auth/token", data=data)


def _enroll(client, container, user):
    headers = token(client, user)
    setup = client.post("/api/v1/auth/mfa/setup", headers=headers).json()
    secret = setup["secret"]
    assert setup["provisioning_uri"].startswith("otpauth://totp/")
    with container.db.session() as s:
        stored = UserRepository(s).get(user).mfa_secret_enc
    assert secret not in stored  # only the encrypted seed is stored
    now = container.clock.now()
    code = totp.code_at(secret, totp.step_of(now))
    r = client.post("/api/v1/auth/mfa/enable", headers=headers, json={"code": code})
    assert r.status_code == 200 and r.json()["mfa_enabled"] is True
    # Enabling revoked the token used to enrol.
    assert client.get("/api/v1/auth/me", headers=headers).status_code == 401
    return secret


def test_mfa_enrolment_and_login(client, container):
    secret = _enroll(client, container, "trader")
    r = _login(client, "trader")
    assert r.status_code == 401 and r.json()["detail"] == "mfa_required"
    assert _login(client, "trader", "000000").status_code == 401
    container.clock.advance(timedelta(seconds=60))
    now = container.clock.now()
    code = totp.code_at(secret, totp.step_of(now))
    r = _login(client, "trader", code)
    assert r.status_code == 200 and r.json()["mfa"] is True
    # The same code cannot be used twice.
    assert _login(client, "trader", code).status_code == 401


def test_admin_actions_require_an_mfa_session_when_configured(client, container):
    container.settings = container.settings.model_copy(update={"require_admin_mfa": True})
    headers = token(client, "admin")  # password only
    r = client.get("/api/v1/users", headers=headers)
    assert r.status_code == 403 and "MFA" in r.json()["detail"]
    # Non-admin endpoints are unaffected.
    assert client.get("/api/v1/auth/me", headers=headers).status_code == 200
    secret = _enroll(client, container, "admin")
    container.clock.advance(timedelta(seconds=60))
    code = totp.code_at(secret, totp.step_of(container.clock.now()))
    mfa_headers = {
        "Authorization": f"Bearer {_login(client, 'admin', code).json()['access_token']}"
    }
    assert client.get("/api/v1/users", headers=mfa_headers).status_code == 200


def test_logout_all_revokes_tokens(client):
    headers = token(client, "viewer")
    assert client.post("/api/v1/auth/logout-all", headers=headers).status_code == 204
    assert client.get("/api/v1/auth/me", headers=headers).status_code == 401
    assert client.get("/api/v1/auth/me", headers=token(client, "viewer")).status_code == 200


def test_admin_resets_lost_mfa(client, container):
    _enroll(client, container, "viewer")
    r = client.post("/api/v1/users/viewer/mfa/reset", headers=token(client, "admin"))
    assert r.status_code == 200 and r.json()["mfa_enabled"] is False
    assert _login(client, "viewer").status_code == 200


def test_unreadable_seed_fails_closed(client, container):
    _enroll(client, container, "viewer")
    from cryptography.fernet import Fernet

    from backend.core.vault import Vault

    container.vault = Vault([Fernet.generate_key().decode()])  # key lost/changed
    assert _login(client, "viewer", "123456").status_code == 401
