"""Encryption of stored secrets (MFA seeds, broker credentials).

Fernet (AES-128-CBC with HMAC-SHA256 authentication) with key rotation: the
first configured key encrypts, every configured key decrypts. Each ciphertext
is bound to a purpose string (associated data, checked on decrypt), so a
ciphertext copied into another column or tenant does not decrypt there.

Plaintext never leaves the backend: API schemas expose only whether a secret
is set and a short fingerprint."""

from __future__ import annotations

import hashlib
import hmac
import json
from functools import lru_cache

from cryptography.fernet import Fernet, InvalidToken, MultiFernet

from backend.core.errors import ConfigurationError


class VaultError(Exception):
    """A secret could not be decrypted (wrong key, tampering or wrong purpose)."""


class Vault:
    def __init__(self, keys: list[str], persistent: bool = True):
        if not keys:
            raise ConfigurationError("no credential encryption key configured")
        try:
            self._fernet = MultiFernet([Fernet(k.strip().encode()) for k in keys])
        except (ValueError, TypeError) as exc:
            raise ConfigurationError(
                "CREDENTIAL_ENCRYPTION_KEYS must be urlsafe-base64 32-byte Fernet keys"
            ) from exc
        self.persistent = persistent

    @classmethod
    def from_settings(cls, settings) -> Vault:
        raw = settings.credential_encryption_keys
        if raw is None:
            return cls([_ephemeral_key()], persistent=False)
        return cls([k for k in raw.get_secret_value().split(",") if k.strip()])

    def encrypt(self, plaintext: str, purpose: str) -> str:
        blob = json.dumps({"p": purpose, "v": plaintext}, separators=(",", ":")).encode()
        return self._fernet.encrypt(blob).decode()

    def decrypt(self, token: str, purpose: str) -> str:
        try:
            data = json.loads(self._fernet.decrypt(token.encode()))
        except (InvalidToken, ValueError) as exc:
            raise VaultError("secret could not be decrypted") from exc
        if not hmac.compare_digest(str(data.get("p")), purpose):
            raise VaultError("secret belongs to another purpose")
        return str(data["v"])

    def rotate(self, token: str) -> str:
        """Re-encrypt under the first (current) key."""
        return self._fernet.rotate(token.encode()).decode()


def fingerprint(value: str) -> str:
    """A short, non-reversible identifier for showing which secret is stored."""
    return hashlib.sha256(value.encode()).hexdigest()[:8]


@lru_cache(maxsize=1)
def _ephemeral_key() -> str:
    # Development only: secrets stored with it cannot be read after a restart.
    return Fernet.generate_key().decode()
