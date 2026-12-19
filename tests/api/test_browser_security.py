from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import select

from backend.api.browser_session import CSRF_COOKIE, CSRF_HEADER, SESSION_COOKIE
from backend.core import totp
from backend.core.cache import MemoryCache
from backend.database.models import MfaRecoveryCode, User
from backend.database.repositories.system import AuditRepository, UserRepository
from backend.database.session import MIGRATIONS_DIR
from tests.api.conftest import PASSWORDS, token


def _browser(client, username="trader"):
    client.base_url = "https://testserver"
    response = client.post(
        "/api/v1/auth/session",
        headers={"Origin": "https://testserver"},
        data={"username": username, "password": PASSWORDS[username]},
    )
    assert response.status_code == 200, response.text
    return response


def test_cookie_login_never_returns_a_javascript_credential_and_requires_csrf(client):
    response = _browser(client)
    cookies = response.headers.get_list("set-cookie")
    assert len(cookies) == 2
    assert all("Secure" in c and "SameSite=strict" in c and "Domain=" not in c for c in cookies)
    assert "HttpOnly" in next(c for c in cookies if c.startswith(SESSION_COOKIE + "="))
    assert client.cookies[SESSION_COOKIE] not in response.text
    assert "access_token" not in response.json()
    assert client.get("/api/v1/auth/session").json()["username"] == "trader"
    assert client.post("/api/v1/auth/logout-all").status_code == 403
    csrf = client.cookies[CSRF_COOKIE]
    next(c for c in client.cookies.jar if c.name == CSRF_COOKIE).value = "forged"
    assert (
        client.post("/api/v1/auth/logout-all", headers={CSRF_HEADER: "forged"}).status_code == 403
    )
    assert client.get("/api/v1/auth/me").status_code == 200
    assert client.get("/api/v1/auth/session").status_code == 200
    assert client.cookies[CSRF_COOKIE] == csrf
    assert client.post("/api/v1/auth/logout-all", headers={CSRF_HEADER: csrf}).status_code == 204
    assert client.get("/api/v1/auth/session").status_code == 401


@pytest.mark.parametrize("origin", [None, "https://unrelated.example", "null"])
def test_cookie_login_refuses_login_csrf(client, origin):
    client.base_url = "https://testserver"
    response = client.post(
        "/api/v1/auth/session",
        headers={"Origin": origin} if origin else {},
        data={"username": "trader", "password": PASSWORDS["trader"]},
    )
    assert response.status_code == 403
    assert SESSION_COOKIE not in client.cookies


def test_browser_password_rotation_replaces_cookie_and_csrf_without_exposing_jwt(client):
    _browser(client)
    before, csrf = client.cookies[SESSION_COOKIE], client.cookies[CSRF_COOKIE]
    response = client.post(
        "/api/v1/auth/password",
        headers={CSRF_HEADER: csrf},
        json={"current_password": PASSWORDS["trader"], "new_password": "New-Strong-Passw0rd!"},
    )
    assert response.status_code == 200 and "access_token" not in response.json()
    assert client.cookies[SESSION_COOKIE] != before
    assert client.post("/api/v1/auth/logout-all", headers={CSRF_HEADER: csrf}).status_code == 403
    assert (
        client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {before}"}).status_code
        == 401
    )


def test_bearer_clients_keep_explicit_credentials_without_cookie_csrf(client):
    headers = token(client, "trader")
    assert SESSION_COOKIE not in client.cookies
    assert client.post("/api/v1/auth/logout-all", headers=headers).status_code == 204


def test_http_does_not_send_the_secure_session_cookie(client):
    _browser(client)
    client.base_url = "http://testserver"
    assert client.get("/api/v1/auth/me").status_code == 401


def test_authenticated_api_limits_are_per_user_and_expire(client, container):
    headers = token(client, "trader")
    viewer = token(client, "viewer")
    now = [0.0]
    container.cache = MemoryCache(monotonic=lambda: now[0])
    container.settings = container.settings.model_copy(update={"api_requests_per_user": 2})
    for _ in range(2):
        assert client.get("/api/v1/auth/me", headers=headers).status_code == 200
    refused = client.get("/api/v1/auth/me", headers=headers)
    assert refused.status_code == 429 and 1 <= int(refused.headers["Retry-After"]) <= 60
    assert client.get("/api/v1/auth/me", headers=viewer).status_code == 200
    now[0] += 61
    assert client.get("/api/v1/auth/me", headers=headers).status_code == 200


def test_cache_outage_keeps_bounded_limits_and_an_independent_emergency_budget(
    client,
    container,
    monkeypatch,
):
    headers = token(client, "trader")
    container.settings = container.settings.model_copy(update={"api_requests_per_ip": 2})
    monkeypatch.setattr(container.cache, "incr", lambda *_: None)
    for _ in range(2):
        response = client.get("/api/v1/auth/me", headers=headers)
        assert response.status_code == 200
        assert response.headers["X-RateLimit-Backend"] == "degraded-local"
    assert client.get("/api/v1/auth/me", headers=headers).status_code == 429
    assert client.get("/health").status_code == 200
    assert (
        client.post(
            "/api/v1/risk/kill-switch/activate",
            headers=headers,
            json={"reason": "Emergency control remains available during the shared cache outage"},
        ).json()["kill_switch"]
        is True
    )


def _enroll(client, container, username="trader"):
    headers = token(client, username)
    secret = client.post("/api/v1/auth/mfa/setup", headers=headers).json()["secret"]
    response = client.post(
        "/api/v1/auth/mfa/enable",
        headers=headers,
        json={"code": totp.code_at(secret, totp.step_of(container.clock.now()))},
    )
    assert response.status_code == 200, response.text
    return secret, response.json()["recovery_codes"]


def _recover(client, code, *, username="trader", password=None):
    return client.post(
        "/api/v1/auth/token",
        data={
            "username": username,
            "password": password or PASSWORDS[username],
            "recovery_code": code,
        },
    )


def test_recovery_codes_are_hashed_hidden_user_bound_and_single_use(client, container):
    _, codes = _enroll(client, container)
    assert len(codes) == len(set(codes)) == 10
    with container.db.session() as s:
        rows = list(s.scalars(select(MfaRecoveryCode)))
        assert len(rows) == 10
        stored = repr([(r.digest, r.user_id) for r in rows])
        audits = repr([e.details for e in AuditRepository(s).list()])
        assert all(code not in stored and code not in audits for code in codes)
    # A different user's password cannot consume this user's recovery code.
    _, viewer_codes = _enroll(client, container, "viewer")
    assert _recover(client, codes[0], username="viewer").status_code == 401
    assert _recover(client, viewer_codes[0], username="viewer").status_code == 200
    response = _recover(client, codes[0])
    assert response.status_code == 200 and response.json()["mfa"]
    auth = {"Authorization": f"Bearer {response.json()['access_token']}"}
    assert "recovery_codes" not in client.get("/api/v1/auth/me", headers=auth).json()
    assert _recover(client, codes[0]).status_code == 401


def test_wrong_password_does_not_spend_a_recovery_code(client, container):
    _, codes = _enroll(client, container)
    assert _recover(client, codes[0], password="Wrong-Passw0rd!").status_code == 401
    assert _recover(client, codes[0]).status_code == 200


def test_concurrent_recovery_code_use_has_exactly_one_success(client, container):
    _, codes = _enroll(client, container)
    with ThreadPoolExecutor(max_workers=2) as pool:
        statuses = list(pool.map(lambda _: _recover(client, codes[0]).status_code, range(2)))
    assert sorted(statuses) == [200, 401]


def test_recovery_rotation_requires_fresh_totp_and_invalidates_old_codes(client, container):
    secret, codes = _enroll(client, container)
    container.clock.advance(timedelta(seconds=60))
    code = totp.code_at(secret, totp.step_of(container.clock.now()))
    response = client.post(
        "/api/v1/auth/token",
        data={"username": "trader", "password": PASSWORDS["trader"], "otp": code},
    )
    auth = {"Authorization": f"Bearer {response.json()['access_token']}"}
    body = {"password": PASSWORDS["trader"], "code": code}
    assert (
        client.post(
            "/api/v1/auth/mfa/recovery-codes",
            headers=auth,
            json=body,
        ).status_code
        == 400
    )
    container.clock.advance(timedelta(seconds=60))
    body["code"] = totp.code_at(secret, totp.step_of(container.clock.now()))
    rotated = client.post("/api/v1/auth/mfa/recovery-codes", headers=auth, json=body)
    assert rotated.status_code == 200
    assert _recover(client, codes[0]).status_code == 401
    assert _recover(client, rotated.json()["recovery_codes"][0]).status_code == 200
    assert client.get("/api/v1/auth/me", headers=auth).status_code == 401


def test_recovery_can_disable_lost_authenticator_and_invalidates_remaining_codes(client, container):
    _, codes = _enroll(client, container)
    auth = {"Authorization": f"Bearer {_recover(client, codes[0]).json()['access_token']}"}
    response = client.post(
        "/api/v1/auth/mfa/disable",
        headers=auth,
        json={"password": PASSWORDS["trader"], "code": codes[1]},
    )
    assert response.status_code == 200 and not response.json()["mfa_enabled"]
    with container.db.session() as s:
        assert list(s.scalars(select(MfaRecoveryCode))) == []
        assert UserRepository(s).get("trader").mfa_secret_enc is None


def test_cookie_enrollment_renews_mfa_session_and_shows_recovery_codes_only_once(client, container):
    container.settings = container.settings.model_copy(update={"require_admin_mfa": True})
    _browser(client, "admin")
    old_session = client.cookies[SESSION_COOKIE]
    headers = {CSRF_HEADER: client.cookies[CSRF_COOKIE]}
    setup = client.post("/api/v1/auth/mfa/setup", headers=headers)
    secret = setup.json()["secret"]
    enabled = client.post(
        "/api/v1/auth/mfa/enable",
        headers=headers,
        json={"code": totp.code_at(secret, totp.step_of(container.clock.now()))},
    )
    assert enabled.status_code == 200 and len(enabled.json()["recovery_codes"]) == 10
    assert "access_token" not in enabled.json()
    assert client.cookies[SESSION_COOKIE] != old_session
    assert client.get("/api/v1/auth/session").json()["mfa"]
    assert "recovery_codes" not in client.get("/api/v1/auth/me").json()
    assert client.get("/api/v1/users").status_code == 200
    assert (
        client.get(
            "/api/v1/auth/me", headers={"Authorization": f"Bearer {old_session}"}
        ).status_code
        == 401
    )


def test_pending_password_browser_can_restore_rotate_and_logout_but_not_trade(client, container):
    with container.db.session() as s:
        UserRepository(s).get("trader").must_change_password = True
    assert _browser(client).json()["password_change_required"]
    assert client.get("/api/v1/auth/session").json()["password_change_required"]
    assert client.get("/api/v1/autopilot").status_code == 403
    changed = client.post(
        "/api/v1/auth/password",
        headers={CSRF_HEADER: client.cookies[CSRF_COOKIE]},
        json={"current_password": PASSWORDS["trader"], "new_password": "New-Strong-Passw0rd!"},
    )
    assert changed.status_code == 200 and not changed.json()["password_change_required"]
    assert client.get("/api/v1/autopilot").status_code == 200
    assert (
        client.post(
            "/api/v1/auth/logout-all", headers={CSRF_HEADER: client.cookies[CSRF_COOKIE]}
        ).status_code
        == 204
    )


@pytest.mark.parametrize("endpoint", ["disable", "recovery-codes"])
def test_mfa_changes_audit_failed_credentials_and_lock_after_ten_failures(
    client, container, endpoint
):
    _, codes = _enroll(client, container)
    auth = {"Authorization": f"Bearer {_recover(client, codes[0]).json()['access_token']}"}
    for _ in range(10):
        response = client.post(
            f"/api/v1/auth/mfa/{endpoint}",
            headers=auth,
            json={"password": "Wrong-Passw0rd!", "code": codes[1]},
        )
        assert response.status_code == 400
    assert (
        client.post(
            f"/api/v1/auth/mfa/{endpoint}",
            headers=auth,
            json={"password": PASSWORDS["trader"], "code": codes[1]},
        ).status_code
        == 403
    )
    action = (
        "auth.mfa_disable_refused"
        if endpoint == "disable"
        else "auth.mfa_recovery_rotation_refused"
    )
    with container.db.session() as s:
        assert UserRepository(s).get("trader").failed_login_count == 10
        assert len([e for e in AuditRepository(s).list() if e.action == action]) == 10
        assert len(list(s.scalars(select(MfaRecoveryCode)))) == 10


def test_admin_mfa_reset_discards_recovery_codes(client, container):
    _, codes = _enroll(client, container)
    assert (
        client.post("/api/v1/users/trader/mfa/reset", headers=token(client, "admin")).status_code
        == 200
    )
    with container.db.session() as s:
        assert list(s.scalars(select(MfaRecoveryCode))) == []
    assert _recover(client, codes[0], password="Wrong-Passw0rd!").status_code == 401


# Columns present at every revision the round trip visits (newer ones are dropped).
USER_KEYS = select(User.id, User.username, User.token_version)


def test_security_schema_roundtrip_preserves_users_and_revokes_old_sessions(client, container):
    headers = token(client, "trader")
    assert client.get("/api/v1/auth/me", headers=headers).status_code == 200
    with container.db.session() as s:
        before = [tuple(u) for u in s.execute(USER_KEYS.order_by(User.id))]
    cfg = Config()
    cfg.set_main_option("script_location", str(MIGRATIONS_DIR))
    cfg.set_main_option("sqlalchemy.url", container.db.url.replace("%", "%%"))
    command.downgrade(cfg, "0019")
    with container.db.session() as s:
        assert [tuple(u) for u in s.execute(USER_KEYS.order_by(User.id))] == before
    command.upgrade(cfg, "head")
    command.check(cfg)
    assert client.get("/api/v1/auth/me", headers=headers).status_code == 401
    assert client.get("/api/v1/auth/me", headers=token(client, "trader")).status_code == 200


def test_signed_requests_count_per_user_not_per_shared_proxy_address(client, container):
    """Behind the dashboard proxy every operator shares one client address."""
    container.settings = container.settings.model_copy(
        update={"api_requests_per_ip": 3, "api_requests_per_user": 100}
    )
    trader, viewer = token(client, "trader"), token(client, "viewer")
    for _ in range(3):
        assert client.get("/api/v1/auth/me", headers=trader).status_code == 200
    assert client.get("/api/v1/auth/me", headers=trader).status_code == 429
    # Another operator from the same address keeps an independent budget...
    assert client.get("/api/v1/auth/me", headers=viewer).status_code == 200
    # ...while unsigned traffic (sign-in attempts) is still limited per address.
    forged = {"Authorization": "Bearer not-a-signed-token"}
    for _ in range(3):
        client.get("/api/v1/auth/me", headers=forged)
    assert client.get("/api/v1/auth/me", headers=forged).status_code == 429


def test_logout_ends_only_this_session(client):
    first, second = token(client, "trader"), token(client, "trader")
    assert client.post("/api/v1/auth/logout", headers=first).status_code == 204
    assert client.get("/api/v1/auth/me", headers=first).status_code == 401
    assert client.get("/api/v1/auth/me", headers=second).status_code == 200


def test_browser_logout_clears_cookies_and_keeps_other_devices_signed_in(client):
    _browser(client)
    other = token(client, "trader")
    csrf = client.cookies[CSRF_COOKIE]
    assert client.post("/api/v1/auth/logout").status_code == 403  # CSRF still applies
    assert client.post("/api/v1/auth/logout", headers={CSRF_HEADER: csrf}).status_code == 204
    assert client.get("/api/v1/auth/session").status_code == 401
    assert client.get("/api/v1/auth/me", headers=other).status_code == 200
