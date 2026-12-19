"""Passkeys (WebAuthn): registration and sign-in ceremonies.

A passkey signs a one-time challenge with a private key that never leaves the
user's device or password manager, after the device verifies the user (PIN,
fingerprint, face). Sign-in with a passkey therefore counts as two factors.

The relying party ID is the host name the dashboard is opened at, taken from the
same forwarded headers the sign-in origin check uses. Browsers refuse passkeys
for IP addresses and for plain HTTP anywhere except ``localhost``, so those are
refused here with an explanation instead of an opaque browser error.

Challenges are random, kept server-side in the cache for a few minutes, and can
be used once: ``take`` deletes the challenge under a lock before it is checked.
"""

from __future__ import annotations

import ipaddress
import json
import secrets
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from webauthn import (
    base64url_to_bytes,
    generate_authentication_options,
    generate_registration_options,
    options_to_json,
    verify_authentication_response,
    verify_registration_response,
)
from webauthn.helpers import bytes_to_base64url
from webauthn.helpers.exceptions import WebAuthnException
from webauthn.helpers.structs import (
    AuthenticatorSelectionCriteria,
    PublicKeyCredentialDescriptor,
    ResidentKeyRequirement,
    UserVerificationRequirement,
)

from backend.core.cache import Cache
from backend.core.errors import LockNotAcquiredError

CHALLENGE_TTL_SECONDS = 300
MAX_PASSKEYS_PER_USER = 10


class PasskeyError(ValueError):
    """A ceremony that cannot go ahead; the message is safe to show the user."""


@dataclass(frozen=True)
class RelyingParty:
    id: str  # host name, e.g. "localhost" or "trading.example.com"
    origin: str  # e.g. "http://localhost:3000"


def relying_party(headers: Any, scheme: str) -> RelyingParty:
    """The relying party for a request reaching the API through the dashboard."""
    host = headers.get("x-forwarded-host") or headers.get("host", "")
    protocol = headers.get("x-forwarded-proto") or scheme
    origin = f"{protocol}://{host}"
    try:
        hostname = (urlsplit(origin).hostname or "").lower()
    except ValueError:
        hostname = ""
    if protocol not in ("http", "https") or not hostname:
        raise PasskeyError("Passkeys could not determine this application's address.")
    try:
        ipaddress.ip_address(hostname)
    except ValueError:
        pass
    else:
        raise PasskeyError(
            "Passkeys need a host name, not an IP address. Open this application at "
            "http://localhost:3000 (instead of 127.0.0.1) or at its DNS name."
        )
    local = hostname == "localhost" or hostname.endswith(".localhost")
    if protocol != "https" and not local:
        raise PasskeyError("Passkeys need HTTPS, except on localhost.")
    return RelyingParty(hostname, origin)


def new_user_handle() -> str:
    return bytes_to_base64url(secrets.token_bytes(32))


# ---- one-time challenges ------------------------------------------------------


def _key(kind: str, ceremony: str) -> str:
    return f"webauthn:{kind}:{ceremony}"


def _start(cache: Cache, kind: str, payload: dict[str, str]) -> str:
    ceremony = secrets.token_urlsafe(24)
    cache.set_json(_key(kind, ceremony), payload, CHALLENGE_TTL_SECONDS)
    return ceremony


def _take(cache: Cache, kind: str, ceremony: str) -> dict[str, str]:
    key = _key(kind, ceremony)
    try:
        with cache.lock(key, ttl_seconds=30):
            payload = cache.get_json(key)
            cache.delete(key)
    except LockNotAcquiredError:
        payload = None
    if not isinstance(payload, dict):
        raise PasskeyError("This passkey request expired or was already used. Try again.")
    return payload


# ---- registration ---------------------------------------------------------------


@dataclass(frozen=True)
class NewPasskey:
    credential_id: str  # base64url
    public_key: bytes
    sign_count: int
    backed_up: bool
    transports: str | None
    rp_id: str


def start_registration(
    cache: Cache,
    rp: RelyingParty,
    *,
    rp_name: str,
    username: str,
    user_handle: str,
    existing: list[str],
) -> tuple[str, dict[str, Any]]:
    """Options for ``navigator.credentials.create`` and the ceremony id to return."""
    options = generate_registration_options(
        rp_id=rp.id,
        rp_name=rp_name,
        user_name=username,
        user_id=base64url_to_bytes(user_handle),
        user_display_name=username,
        timeout=CHALLENGE_TTL_SECONDS * 1000,
        authenticator_selection=AuthenticatorSelectionCriteria(
            resident_key=ResidentKeyRequirement.REQUIRED,
            user_verification=UserVerificationRequirement.REQUIRED,
        ),
        exclude_credentials=[
            PublicKeyCredentialDescriptor(id=base64url_to_bytes(cid)) for cid in existing
        ],
    )
    ceremony = _start(
        cache,
        "register",
        {
            "challenge": bytes_to_base64url(options.challenge),
            "rp_id": rp.id,
            "origin": rp.origin,
            "username": username,
        },
    )
    return ceremony, json.loads(options_to_json(options))


def finish_registration(
    cache: Cache, rp: RelyingParty, *, ceremony: str, username: str, credential: dict[str, Any]
) -> NewPasskey:
    state = _take(cache, "register", ceremony)
    if state.get("username") != username or state.get("rp_id") != rp.id:
        raise PasskeyError("This passkey request belongs to another session. Try again.")
    try:
        verified = verify_registration_response(
            credential=credential,
            expected_challenge=base64url_to_bytes(state["challenge"]),
            expected_rp_id=rp.id,
            expected_origin=state["origin"],
            require_user_verification=True,
        )
    except (WebAuthnException, KeyError, TypeError, ValueError) as exc:
        raise PasskeyError("The passkey could not be verified. Try again.") from exc
    transports = (credential.get("response") or {}).get("transports") or []
    clean = [t for t in transports if isinstance(t, str) and t.isascii() and len(t) <= 32]
    return NewPasskey(
        credential_id=bytes_to_base64url(verified.credential_id),
        public_key=verified.credential_public_key,
        sign_count=verified.sign_count,
        backed_up=bool(verified.credential_backed_up),
        transports=",".join(clean)[:256] or None,
        rp_id=rp.id,
    )


# ---- sign-in -----------------------------------------------------------------------


def start_authentication(cache: Cache, rp: RelyingParty) -> tuple[str, dict[str, Any]]:
    """Options for ``navigator.credentials.get`` with discoverable credentials:
    the browser offers the passkeys it holds for this host; no username needed."""
    options = generate_authentication_options(
        rp_id=rp.id,
        timeout=CHALLENGE_TTL_SECONDS * 1000,
        user_verification=UserVerificationRequirement.REQUIRED,
    )
    ceremony = _start(
        cache,
        "login",
        {
            "challenge": bytes_to_base64url(options.challenge),
            "rp_id": rp.id,
            "origin": rp.origin,
        },
    )
    return ceremony, json.loads(options_to_json(options))


def credential_id_of(credential: dict[str, Any]) -> str:
    cid = credential.get("rawId") or credential.get("id")
    if not isinstance(cid, str) or not cid or len(cid) > 1400:
        raise PasskeyError("The passkey response was incomplete. Try again.")
    return cid


def user_handle_of(credential: dict[str, Any]) -> str | None:
    handle = (credential.get("response") or {}).get("userHandle")
    return handle if isinstance(handle, str) and handle else None


def finish_authentication(
    cache: Cache,
    rp: RelyingParty,
    *,
    ceremony: str,
    credential: dict[str, Any],
    public_key: bytes,
    sign_count: int,
    stored_rp_id: str,
) -> int:
    """Verify the assertion; returns the new signature counter."""
    state = _take(cache, "login", ceremony)
    if state.get("rp_id") != rp.id or stored_rp_id != rp.id:
        raise PasskeyError("This passkey was made for a different address.")
    try:
        verified = verify_authentication_response(
            credential=credential,
            expected_challenge=base64url_to_bytes(state["challenge"]),
            expected_rp_id=rp.id,
            expected_origin=state["origin"],
            credential_public_key=public_key,
            credential_current_sign_count=sign_count,
            require_user_verification=True,
        )
    except (WebAuthnException, KeyError, TypeError, ValueError) as exc:
        raise PasskeyError("The passkey could not be verified.") from exc
    return verified.new_sign_count
