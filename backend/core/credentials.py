"""Versioned platform credentials, encrypted through the existing purpose-bound vault."""

from __future__ import annotations

import json
import re
import sqlite3
from contextlib import nullcontext
from dataclasses import dataclass, field

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from backend.core.clock import Clock
from backend.core.errors import ConfigurationError, LockNotAcquiredError, RiskControlStateError
from backend.core.logging import redact, register_secrets
from backend.core.vault import Vault, VaultError, fingerprint
from backend.database.models import PlatformSecret
from backend.database.repositories.system import AuditRepository
from backend.database.session import Database


@dataclass(frozen=True)
class SavedCredential:
    name: str
    version: int
    values: dict[str, str] = field(repr=False)


@dataclass(frozen=True)
class CredentialSnapshot:
    versions: tuple[tuple[str, int], ...]
    saved: tuple[SavedCredential, ...]


class PlatformCredentials:
    def __init__(self, db: Database, vault: Vault, clock: Clock, mode: str):
        self.db, self.vault, self.clock = db, vault, clock
        self.mode = mode

    @staticmethod
    def _name(name: str) -> None:
        if re.fullmatch(r"[a-z][a-z0-9._:-]{0,63}", name) is None:
            raise ValueError("Invalid credential name.")

    @staticmethod
    def _purpose(name: str, version: int) -> str:
        return f"platform-credential:v1:{name}:{version}"

    # Connection settings that are not secrets. Registering them for redaction would
    # blank ordinary text (a port number, host or address) in logs, audit details and
    # notifications. Any other field, including future ones, is treated as secret.
    PUBLIC_FIELDS = frozenset(
        (
            "broker",
            "security",
            "format",
            "host",
            "port",
            "from",
            "to",
            "account_id",
            "verified_capability",
            "verification_context",
        )
    )

    @classmethod
    def _register(cls, values: dict[str, str]) -> None:
        register_secrets(value for name, value in values.items() if name not in cls.PUBLIC_FIELDS)

    def versions(self) -> tuple[tuple[str, int], ...]:
        with self.db.session() as s:
            return tuple(
                (name, version)
                for name, version in s.execute(
                    select(PlatformSecret.name, PlatformSecret.version).order_by(
                        PlatformSecret.name
                    )
                )
            )

    def read(self, name: str) -> SavedCredential | None:
        self._name(name)
        with self.db.session() as s:
            row = s.get(PlatformSecret, name)
            if row is None or row.ciphertext is None:
                return None
            return self._decrypt(row)

    def snapshot(self) -> CredentialSnapshot:
        """One database read binds transport credentials to their exact revisions."""
        with self.db.session() as s:
            rows = list(s.scalars(select(PlatformSecret).order_by(PlatformSecret.name)))
            return CredentialSnapshot(
                tuple((row.name, row.version) for row in rows),
                tuple(self._decrypt(row) for row in rows if row.ciphertext is not None),
            )

    def _decrypt(self, row: PlatformSecret) -> SavedCredential:
        if row.ciphertext is None:
            raise VaultError("This credential has been cleared. Reconnect in Setup.")
        plaintext = self.vault.decrypt(row.ciphertext, self._purpose(row.name, row.version))
        try:
            values = json.loads(plaintext)
        except json.JSONDecodeError:
            raise VaultError("Saved credentials are invalid. Reconnect in Setup.") from None
        if (
            not isinstance(values, dict)
            or not values
            or any(
                not isinstance(k, str) or not k or not isinstance(v, str) or not v
                for k, v in values.items()
            )
        ):
            raise VaultError("Saved credentials are invalid. Reconnect in Setup.")
        self._register(values)
        return SavedCredential(row.name, row.version, values)

    def save(
        self,
        name: str,
        values: dict[str, str] | None,
        *,
        expected_version: int,
        actor: str,
        reason: str,
        session: Session | None = None,
    ) -> int:
        if self.mode != "paper":
            raise RiskControlStateError("Setup credentials can be changed only in paper mode.")
        self._name(name)
        if not self.vault.persistent:
            raise ConfigurationError(
                "Persistent credential encryption is not configured on this host. "
                "Stored credentials would be unreadable by the worker after a restart."
            )
        if expected_version < 0 or actor == "system" or not actor.strip() or len(actor) > 64:
            raise ValueError("A human operator and the current credential version are required.")
        if values is not None:
            if not values or any(
                not isinstance(k, str) or not k or not isinstance(v, str) or not v
                for k, v in values.items()
            ):
                raise ValueError("Credentials must contain nonempty named secret values.")
            self._register(values)
        reason = redact(reason.strip())
        if not 3 <= len(reason) <= 500:
            raise ValueError("Give a reason between 3 and 500 characters.")
        now = self.clock.now()
        version = expected_version + 1
        plaintext = json.dumps(values, sort_keys=True) if values is not None else None
        fields = {
            "version": version,
            "ciphertext": (
                self.vault.encrypt(plaintext, self._purpose(name, version))
                if plaintext is not None
                else None
            ),
            "fingerprint": fingerprint(plaintext) if plaintext is not None else None,
            "updated_at": now,
            "updated_by": actor,
        }
        try:
            with self.db.session() if session is None else nullcontext(session) as s:
                if expected_version == 0:
                    s.add(PlatformSecret(name=name, **fields))
                else:
                    changed = s.execute(
                        update(PlatformSecret)
                        .where(
                            PlatformSecret.name == name, PlatformSecret.version == expected_version
                        )
                        .values(**fields)
                    )
                    if changed.rowcount != 1:
                        raise LockNotAcquiredError(
                            "Credentials changed. Refresh Setup before saving."
                        )
                AuditRepository(s).record(
                    actor,
                    "credentials.saved" if values is not None else "credentials.cleared",
                    now,
                    "platform_credential",
                    name,
                    {"reason": reason, "version": version},
                )
                s.flush()
                return version
        except IntegrityError:
            raise LockNotAcquiredError(
                "Credentials changed. Refresh Setup before saving."
            ) from None
        except OperationalError as exc:
            if isinstance(
                exc.orig, sqlite3.OperationalError
            ) and exc.orig.sqlite_errorcode & 0xFF in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise LockNotAcquiredError(
                    "Another credential update is in progress. Refresh Setup before saving."
                ) from None
            raise
