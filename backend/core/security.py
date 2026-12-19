"""Password hashing (Argon2id) and JWT access tokens."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

from backend.core.clock import Clock, SystemClock
from backend.core.enums import Role
from backend.core.errors import AuthenticationError

MIN_PASSWORD_LENGTH = 12
TOKEN_ISSUER = "ai-trading-system"  # noqa: S105 - JWT issuer claim, not a secret

# The bootstrap administrator created by `trading init-db` on an empty database.
# The password is public (docs/SETUP.md); the account can do nothing but change
# it until the first login sets a new one, and the default is never accepted again.
DEFAULT_ADMIN_USERNAME = "admin"
DEFAULT_ADMIN_PASSWORD = "ChangeMe-Admin-1!"  # noqa: S105 - documented one-time default

_hasher = PasswordHasher()


def validate_password_strength(password: str) -> None:
    if len(password) < MIN_PASSWORD_LENGTH:
        raise ValueError(f"password must be at least {MIN_PASSWORD_LENGTH} characters")
    classes = sum(
        [
            any(c.islower() for c in password),
            any(c.isupper() for c in password),
            any(c.isdigit() for c in password),
            any(not c.isalnum() for c in password),
        ]
    )
    if classes < 3:
        raise ValueError(
            "password must contain at least three of: lowercase, uppercase, digit, symbol"
        )


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(password: str, password_hash: str) -> bool:
    try:
        return _hasher.verify(password_hash, password)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


def needs_rehash(password_hash: str) -> bool:
    return _hasher.check_needs_rehash(password_hash)


# Sign-in methods that prove a second factor: a one-time code, or a passkey
# (a hardware-bound key used after the device verified the user).
SECOND_FACTOR_AMR = frozenset({"otp", "hwk"})


@dataclass(frozen=True, slots=True)
class TokenClaims:
    subject: str
    role: Role
    issued_at: datetime
    expires_at: datetime
    token_id: str
    version: int = 0  # the user's token_version when issued
    mfa: bool = False  # the session passed a second factor


def create_access_token(
    subject: str,
    role: Role,
    secret: str,
    expires_minutes: int,
    algorithm: str = "HS256",
    clock: Clock | None = None,
    *,
    version: int = 0,
    mfa: bool = False,
    amr: list[str] | None = None,
) -> tuple[str, TokenClaims]:
    """``amr`` lists the sign-in methods (RFC 8176); by default password, plus a
    one-time code when ``mfa``. A passkey session passes ``["hwk", "user"]``."""
    if amr is None:
        amr = ["pwd", "otp"] if mfa else ["pwd"]
    mfa = bool(SECOND_FACTOR_AMR & set(amr))
    now = (clock or SystemClock()).now()
    claims = TokenClaims(
        subject=subject,
        role=role,
        issued_at=now,
        expires_at=now + timedelta(minutes=expires_minutes),
        token_id=uuid.uuid4().hex,
        version=version,
        mfa=mfa,
    )
    payload = {
        "sub": subject,
        "role": role.value,
        "iat": int(now.timestamp()),
        "exp": int(claims.expires_at.timestamp()),
        "jti": claims.token_id,
        "iss": TOKEN_ISSUER,
        "ver": version,
        "amr": amr,
    }
    return jwt.encode(payload, secret, algorithm=algorithm), claims


def decode_access_token(
    token: str, secret: str, algorithm: str = "HS256", clock: Clock | None = None
) -> TokenClaims:
    try:
        payload = jwt.decode(
            token,
            secret,
            algorithms=[algorithm],
            issuer=TOKEN_ISSUER,
            options={"require": ["sub", "role", "exp", "iat", "jti", "iss"], "verify_exp": False},
        )
    except jwt.PyJWTError as exc:
        raise AuthenticationError("invalid token") from exc
    now = (clock or SystemClock()).now()
    if int(payload["exp"]) <= int(now.timestamp()):
        raise AuthenticationError("token expired")
    try:
        role = Role(payload["role"])
    except ValueError as exc:
        raise AuthenticationError("invalid token role") from exc
    return TokenClaims(
        subject=str(payload["sub"]),
        role=role,
        issued_at=datetime.fromtimestamp(int(payload["iat"]), tz=UTC),
        expires_at=datetime.fromtimestamp(int(payload["exp"]), tz=UTC),
        token_id=str(payload["jti"]),
        version=int(payload.get("ver", 0)),
        mfa=bool(SECOND_FACTOR_AMR & set(payload.get("amr") or [])),
    )
