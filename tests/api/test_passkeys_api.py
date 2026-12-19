"""Passkeys: registration, passwordless sign-in, second-factor rules and removal.

A software authenticator makes real P-256 keys, attestation and signatures, so the
server-side WebAuthn verification runs unmodified.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import struct

import cbor2
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from webauthn.helpers import bytes_to_base64url as b64

from backend.api.browser_session import CSRF_COOKIE, CSRF_HEADER, SESSION_COOKIE
from backend.core.enums import Role
from backend.core.security import create_access_token
from backend.database.models import MfaRecoveryCode, Passkey
from backend.database.repositories.system import UserRepository
from tests.api.conftest import PASSWORDS

ORIGIN = "https://testserver"
RP_ID = "testserver"


class SoftAuthenticator:
    def __init__(self, rp_id: str = RP_ID, origin: str = ORIGIN):
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.cred_id = b64(os.urandom(32))
        self.rp_id, self.origin = rp_id, origin
        self.count = 0
        self.user_handle: str | None = None

    def _cose_key(self) -> bytes:
        n = self.key.public_key().public_numbers()
        return cbor2.dumps(
            {1: 2, 3: -7, -1: 1, -2: n.x.to_bytes(32, "big"), -3: n.y.to_bytes(32, "big")}
        )

    def _client_data(self, kind: str, challenge: str, origin: str | None) -> bytes:
        data = {"type": kind, "challenge": challenge, "origin": origin or self.origin}
        return json.dumps({**data, "crossOrigin": False}).encode()

    def create(self, options: dict, *, uv: bool = True) -> dict:
        self.user_handle = options["user"]["id"]
        client = self._client_data("webauthn.create", options["challenge"], None)
        flags = 0x01 | (0x04 if uv else 0) | 0x40  # user present, verified, attested data
        raw_id = _unb64(self.cred_id)
        auth = (
            hashlib.sha256(options["rp"]["id"].encode()).digest()
            + bytes([flags])
            + struct.pack(">I", 0)
            + bytes(16)
            + struct.pack(">H", len(raw_id))
            + raw_id
            + self._cose_key()
        )
        attestation = cbor2.dumps({"fmt": "none", "attStmt": {}, "authData": auth})
        return {
            "id": self.cred_id,
            "rawId": self.cred_id,
            "type": "public-key",
            "response": {
                "clientDataJSON": b64(client),
                "attestationObject": b64(attestation),
                "transports": ["internal", "hybrid"],
            },
            "clientExtensionResults": {},
        }

    def get(self, options: dict, *, uv: bool = True, origin: str | None = None) -> dict:
        self.count += 1
        client = self._client_data("webauthn.get", options["challenge"], origin)
        flags = 0x01 | (0x04 if uv else 0)
        auth = (
            hashlib.sha256(self.rp_id.encode()).digest()
            + bytes([flags])
            + struct.pack(">I", self.count)
        )
        signature = self.key.sign(auth + hashlib.sha256(client).digest(), ec.ECDSA(hashes.SHA256()))
        return {
            "id": self.cred_id,
            "rawId": self.cred_id,
            "type": "public-key",
            "response": {
                "clientDataJSON": b64(client),
                "authenticatorData": b64(auth),
                "signature": b64(signature),
                "userHandle": self.user_handle,
            },
            "clientExtensionResults": {},
        }


def _unb64(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def _sign_in(client, username="trader"):
    client.base_url = ORIGIN
    client.cookies.clear()
    r = client.post(
        "/api/v1/auth/session",
        headers={"Origin": ORIGIN},
        data={"username": username, "password": PASSWORDS[username]},
    )
    assert r.status_code == 200, r.text
    return r


def _csrf(client) -> dict[str, str]:
    return {CSRF_HEADER: client.cookies[CSRF_COOKIE]}


def _register(client, authenticator: SoftAuthenticator, name="Laptop", *, uv=True):
    r = client.post("/api/v1/auth/passkeys/register/options", headers=_csrf(client))
    assert r.status_code == 200, r.text
    started = r.json()
    options = started["options"]
    assert options["rp"]["id"] == RP_ID
    assert options["authenticatorSelection"]["residentKey"] == "required"
    assert options["authenticatorSelection"]["userVerification"] == "required"
    credential = authenticator.create(options, uv=uv)
    return client.post(
        "/api/v1/auth/passkeys/register",
        headers=_csrf(client),
        json={"ceremony": started["ceremony"], "name": name, "credential": credential},
    )


def _passkey_login(client, authenticator: SoftAuthenticator, **kwargs):
    client.base_url = ORIGIN
    client.cookies.clear()
    r = client.post("/api/v1/auth/passkeys/login/options", headers={"Origin": ORIGIN})
    assert r.status_code == 200, r.text
    started = r.json()
    assert (
        "allowCredentials" not in started["options"] or not started["options"]["allowCredentials"]
    )
    credential = authenticator.get(started["options"], **kwargs)
    response = client.post(
        "/api/v1/auth/passkeys/session",
        headers={"Origin": ORIGIN},
        json={"ceremony": started["ceremony"], "credential": credential},
    )
    return response, started["ceremony"], credential


def _password_login(client, username="trader", **extra):
    data = {"username": username, "password": PASSWORDS[username], **extra}
    return client.post("/api/v1/auth/token", data=data)


def test_first_passkey_issues_recovery_codes_and_a_two_factor_session(client, container):
    _sign_in(client)
    old_session = client.cookies[SESSION_COOKIE]
    r = _register(client, SoftAuthenticator())
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["passkey"]["name"] == "Laptop" and len(body["recovery_codes"]) >= 8
    # This browser's session was renewed as two-factor; the old token is revoked.
    assert client.cookies[SESSION_COOKIE] != old_session
    assert client.get("/api/v1/auth/session").json()["mfa"] is True
    bearer = {"Authorization": f"Bearer {old_session}"}
    assert client.get("/api/v1/auth/me", headers=bearer).status_code == 401
    listed = client.get("/api/v1/auth/passkeys").json()
    assert [p["name"] for p in listed] == ["Laptop"]
    with container.db.session() as s:
        user = UserRepository(s).get("trader")
        stored = s.query(Passkey).one()
        assert stored.rp_id == RP_ID and user.webauthn_user_id
        assert user.webauthn_user_id != b64(b"trader")  # a random handle, not the name
    status = client.get("/api/v1/setup").json()
    assert status["mfa_enabled"] is True and status["passkeys"] == 1
    assert status["totp_enabled"] is False


def test_passkey_sign_in_is_passwordless_two_factor_and_single_use(client, container):
    authenticator = SoftAuthenticator()
    _sign_in(client)
    assert _register(client, authenticator).status_code == 200
    r, ceremony, credential = _passkey_login(client, authenticator)
    assert r.status_code == 200, r.text
    assert r.json()["username"] == "trader" and r.json()["mfa"] is True
    assert "access_token" not in r.json()  # browser sessions never expose the JWT
    assert client.get("/api/v1/auth/session").json()["mfa"] is True
    # Replaying the same signed response: the challenge was used up.
    replay = client.post(
        "/api/v1/auth/passkeys/session",
        headers={"Origin": ORIGIN},
        json={"ceremony": ceremony, "credential": credential},
    )
    assert replay.status_code == 401
    with container.db.session() as s:
        stored = s.query(Passkey).one()
        assert stored.sign_count == 1 and stored.last_used_at is not None


def test_password_sign_in_needs_a_second_factor_once_a_passkey_exists(client):
    _sign_in(client)
    codes = _register(client, SoftAuthenticator()).json()["recovery_codes"]
    r = _password_login(client)
    assert r.status_code == 401 and r.json()["detail"] == "mfa_required"
    # No authenticator is enrolled: no code can stand in for the passkey.
    assert _password_login(client, otp="123456").status_code == 401
    r = _password_login(client, recovery_code=codes[0])
    assert r.status_code == 200 and r.json()["mfa"] is True


def test_unverified_wrong_origin_and_unknown_passkeys_are_refused(client):
    authenticator = SoftAuthenticator()
    _sign_in(client)
    # Registration without user verification (no PIN or biometric) is refused.
    assert _register(client, SoftAuthenticator(), uv=False).status_code == 400
    assert _register(client, authenticator).status_code == 200
    assert _passkey_login(client, authenticator, uv=False)[0].status_code == 401
    assert (
        _passkey_login(client, authenticator, origin="https://evil.example")[0].status_code == 401
    )
    stranger = SoftAuthenticator()
    stranger.user_handle = authenticator.user_handle
    assert _passkey_login(client, stranger)[0].status_code == 401
    # The real passkey still works after the refusals.
    assert _passkey_login(client, authenticator)[0].status_code == 200


def test_passkey_sign_in_requires_the_applications_own_page(client):
    client.base_url = ORIGIN
    r = client.post(
        "/api/v1/auth/passkeys/login/options", headers={"Origin": "https://evil.example"}
    )
    assert r.status_code == 403


def test_ip_address_hosts_get_a_clear_explanation(client):
    client.base_url = "http://127.0.0.1:3000"
    r = client.post(
        "/api/v1/auth/passkeys/login/options", headers={"Origin": "http://127.0.0.1:3000"}
    )
    assert r.status_code == 400 and "localhost" in r.json()["detail"]


def test_plain_http_is_allowed_only_on_localhost(client):
    client.base_url = "http://localhost:3000"
    r = client.post(
        "/api/v1/auth/passkeys/login/options", headers={"Origin": "http://localhost:3000"}
    )
    assert r.status_code == 200 and r.json()["options"]["rpId"] == "localhost"
    client.base_url = "http://trading.example"
    r = client.post(
        "/api/v1/auth/passkeys/login/options", headers={"Origin": "http://trading.example"}
    )
    assert r.status_code == 400 and "HTTPS" in r.json()["detail"]


def test_a_password_only_session_cannot_add_passkeys_to_a_protected_account(client, container):
    _sign_in(client)
    assert _register(client, SoftAuthenticator()).status_code == 200
    with container.db.session() as s:
        version = UserRepository(s).get("trader").token_version
    settings = container.settings
    weak, _ = create_access_token(
        "trader",
        Role.TRADER,
        settings.effective_jwt_secret(),
        5,
        clock=container.clock,
        version=version,
        mfa=False,
    )
    headers = {"Authorization": f"Bearer {weak}"}
    r = client.post("/api/v1/auth/passkeys/register/options", headers=headers)
    assert r.status_code == 403


def test_removing_the_last_passkey_needs_the_password_and_drops_recovery_codes(client, container):
    _sign_in(client)
    assert _register(client, SoftAuthenticator()).status_code == 200
    passkey_id = client.get("/api/v1/auth/passkeys").json()[0]["id"]
    url = f"/api/v1/auth/passkeys/{passkey_id}/remove"
    r = client.post(url, headers=_csrf(client), json={"password": "wrong-password"})
    assert r.status_code == 400
    r = client.post(url, headers=_csrf(client), json={"password": PASSWORDS["trader"]})
    assert r.status_code == 200 and r.json() == []
    assert client.get("/api/v1/auth/session").json()["mfa"] is False
    with container.db.session() as s:
        assert s.query(MfaRecoveryCode).count() == 0
    # Back to password-only sign-in.
    assert _password_login(client).status_code == 200


def test_a_passkey_session_satisfies_required_admin_mfa(client, container):
    container.settings = container.settings.model_copy(update={"require_admin_mfa": True})
    authenticator = SoftAuthenticator()
    _sign_in(client, "admin")
    assert client.get("/api/v1/users").status_code == 403
    assert _register(client, authenticator).status_code == 200
    assert _passkey_login(client, authenticator)[0].status_code == 200
    assert client.get("/api/v1/users").status_code == 200


def test_authenticator_setup_includes_a_scannable_qr_code(client):
    _sign_in(client)
    r = client.post("/api/v1/auth/mfa/setup", headers=_csrf(client))
    assert r.status_code == 200
    body = r.json()
    assert body["qr_code"].startswith("data:image/svg+xml")
    assert body["provisioning_uri"].startswith("otpauth://totp/")


def test_admin_mfa_reset_also_removes_passkeys(client, container):
    _sign_in(client)
    assert _register(client, SoftAuthenticator()).status_code == 200
    admin = {
        "Authorization": "Bearer "
        + client.post(
            "/api/v1/auth/token", data={"username": "admin", "password": PASSWORDS["admin"]}
        ).json()["access_token"]
    }
    assert client.post("/api/v1/users/trader/mfa/reset", headers=admin).status_code == 200
    with container.db.session() as s:
        assert s.query(Passkey).count() == 0
    # Password-only sign-in works again, so the user can enrol afresh.
    assert _password_login(client).status_code == 200
