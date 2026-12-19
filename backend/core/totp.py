"""Time-based one-time passwords (RFC 6238; HMAC-SHA1, 6 digits, 30 s steps),
compatible with common authenticator apps.

``verify`` accepts the current step and one step either side (clock skew) and
returns the matched step so callers can refuse its reuse (replay)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import struct
from datetime import datetime
from urllib.parse import quote

import segno

STEP_SECONDS = 30
DIGITS = 6


def new_secret() -> str:
    """A random 160-bit secret, base32 without padding."""
    return base64.b32encode(secrets.token_bytes(20)).decode().rstrip("=")


def _key(secret: str) -> bytes:
    padded = secret.upper() + "=" * (-len(secret) % 8)
    return base64.b32decode(padded)


def code_at(secret: str, step: int, digits: int = DIGITS, digest=hashlib.sha1) -> str:
    mac = hmac.new(_key(secret), struct.pack(">Q", step), digest).digest()
    offset = mac[-1] & 0x0F
    value = struct.unpack(">I", mac[offset : offset + 4])[0] & 0x7FFFFFFF
    return str(value % 10**digits).zfill(digits)


def step_of(ts: datetime) -> int:
    return int(ts.timestamp()) // STEP_SECONDS


def verify(secret: str, code: str, now: datetime, *, last_step: int | None = None) -> int | None:
    """The step the code belongs to, or None. A step at or before ``last_step``
    (already used) is refused."""
    code = (code or "").strip().replace(" ", "")
    if not (code.isdigit() and len(code) == DIGITS):
        return None
    current = step_of(now)
    for step in (current - 1, current, current + 1):
        if last_step is not None and step <= last_step:
            continue
        if hmac.compare_digest(code_at(secret, step), code):
            return step
    return None


def provisioning_uri(secret: str, account: str, issuer: str) -> str:
    return (
        f"otpauth://totp/{quote(issuer)}:{quote(account)}?secret={secret}"
        f"&issuer={quote(issuer)}&algorithm=SHA1&digits={DIGITS}&period={STEP_SECONDS}"
    )


def qr_code(uri: str) -> str:
    """The provisioning URI as a QR code: an SVG ``data:`` URI, dark on white so it
    scans in either colour theme."""
    return segno.make(uri, error="m").svg_data_uri(scale=6, border=4, dark="#000", light="#fff")
