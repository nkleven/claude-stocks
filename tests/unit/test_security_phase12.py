"""TOTP (RFC 6238 vectors), the credential vault and token claims."""

from __future__ import annotations

import base64
import hashlib
from datetime import UTC, datetime

import pytest
from cryptography.fernet import Fernet

from backend.core import totp
from backend.core.enums import Role
from backend.core.errors import ConfigurationError
from backend.core.security import create_access_token, decode_access_token
from backend.core.vault import Vault, VaultError, fingerprint

RFC_SECRET = base64.b32encode(b"12345678901234567890").decode()


@pytest.mark.parametrize(
    ("t", "expected"),
    [
        (59, "94287082"),
        (1111111109, "07081804"),
        (1234567890, "89005924"),
        (2000000000, "69279037"),
    ],
)
def test_rfc6238_sha1_vectors(t, expected):
    assert totp.code_at(RFC_SECRET, t // 30, digits=8, digest=hashlib.sha1) == expected


def test_verify_accepts_adjacent_steps_and_refuses_replay():
    secret = totp.new_secret()
    now = datetime(2025, 1, 1, 12, 0, 10, tzinfo=UTC)
    step = totp.step_of(now)
    code = totp.code_at(secret, step)
    assert totp.verify(secret, code, now) == step
    assert totp.verify(secret, totp.code_at(secret, step - 1), now) == step - 1
    assert totp.verify(secret, totp.code_at(secret, step - 3), now) is None
    assert totp.verify(secret, code, now, last_step=step) is None  # replay
    assert totp.verify(secret, "12a456", now) is None
    assert totp.provisioning_uri(secret, "ops", "ats").startswith("otpauth://totp/ats:ops?")


def test_vault_round_trip_purpose_binding_and_rotation():
    k1, k2 = Fernet.generate_key().decode(), Fernet.generate_key().decode()
    old = Vault([k1])
    token = old.encrypt("s3cr3t", "broker:org1:paper")
    assert "s3cr3t" not in token
    assert old.decrypt(token, "broker:org1:paper") == "s3cr3t"
    with pytest.raises(VaultError):
        old.decrypt(token, "broker:org2:paper")  # copied to another tenant
    rotated = Vault([k2, k1])  # new key first; old still decrypts
    assert rotated.decrypt(token, "broker:org1:paper") == "s3cr3t"
    new_token = rotated.rotate(token)
    assert Vault([k2]).decrypt(new_token, "broker:org1:paper") == "s3cr3t"
    with pytest.raises(VaultError):
        Vault([k2]).decrypt(token, "broker:org1:paper")
    with pytest.raises(VaultError):
        old.decrypt(token[:-4] + "AAAA", "broker:org1:paper")
    with pytest.raises(ConfigurationError):
        Vault(["not-a-key"])
    assert len(fingerprint("s3cr3t")) == 8


def test_token_carries_version_and_mfa():
    tok, _ = create_access_token("u", Role.ADMIN, "k" * 40, 5, version=3, mfa=True)
    claims = decode_access_token(tok, "k" * 40)
    assert claims.version == 3 and claims.mfa is True
    tok, _ = create_access_token("u", Role.ADMIN, "k" * 40, 5)
    claims = decode_access_token(tok, "k" * 40)
    assert claims.version == 0 and claims.mfa is False
