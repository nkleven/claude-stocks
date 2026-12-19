"""Passkeys: add, list and remove your own, and sign in with one (no password).

A passkey sign-in counts as a second factor (``amr`` = hwk + user): the device
holds the key and verified the user before signing. Adding a passkey to an
account that already has a second factor needs a session that passed one, so a
stolen password-only session cannot plant a persistent way in. The first second
factor (passkey or authenticator) creates one-use recovery codes.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status

from backend.api.browser_session import require_login_origin
from backend.api.deps import CurrentUser, get_container, get_current_user
from backend.api.routers.auth import MAX_FAILED_LOGINS, _browser_response, _issue_token
from backend.api.schemas import (
    BrowserSession,
    PasskeyAdded,
    PasskeyLogin,
    PasskeyOptions,
    PasskeyOut,
    PasskeyRegister,
    PasskeyRemove,
)
from backend.api.throttle import LoginThrottle
from backend.container import AppContainer
from backend.core import passkeys, recovery_codes
from backend.core.enums import Role
from backend.core.security import verify_password
from backend.database.models import Passkey, User
from backend.database.repositories.system import (
    AuditRepository,
    PasskeyRepository,
    UserRepository,
    has_second_factor,
)

router = APIRouter(prefix="/api/v1/auth/passkeys", tags=["auth"])

PASSKEY_AMR = ["hwk", "user"]


def _rp(request: Request) -> passkeys.RelyingParty:
    try:
        return passkeys.relying_party(request.headers, request.url.scheme)
    except passkeys.PasskeyError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc


def _require_verified_session(s, row, user: CurrentUser) -> None:
    if has_second_factor(s, row) and not user.mfa:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "Sign in with your passkey or authenticator code before changing passkeys.",
        )


@router.get("", response_model=list[PasskeyOut])
def list_passkeys(
    user: CurrentUser = Depends(get_current_user),
    container: AppContainer = Depends(get_container),
):
    with container.db.session() as s:
        row = UserRepository(s).get(user.username)
        return [PasskeyOut.model_validate(p) for p in PasskeyRepository(s).for_user(row.id)]


@router.post("/register/options", response_model=PasskeyOptions)
def registration_options(
    request: Request,
    user: CurrentUser = Depends(get_current_user),
    container: AppContainer = Depends(get_container),
):
    rp = _rp(request)
    with container.db.session() as s:
        row = UserRepository(s).get(user.username)
        _require_verified_session(s, row, user)
        existing = PasskeyRepository(s).for_user(row.id)
        if len(existing) >= passkeys.MAX_PASSKEYS_PER_USER:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                f"An account can hold at most {passkeys.MAX_PASSKEYS_PER_USER} passkeys. "
                "Remove one first.",
            )
        if not row.webauthn_user_id:
            row.webauthn_user_id = passkeys.new_user_handle()
        ceremony, options = passkeys.start_registration(
            container.cache,
            rp,
            rp_name=container.settings.app_name,
            username=row.username,
            user_handle=row.webauthn_user_id,
            existing=[p.credential_id for p in existing],
        )
    return PasskeyOptions(ceremony=ceremony, options=options)


@router.post("/register", response_model=PasskeyAdded)
def register(
    body: PasskeyRegister,
    request: Request,
    response: Response,
    user: CurrentUser = Depends(get_current_user),
    container: AppContainer = Depends(get_container),
):
    rp = _rp(request)
    now = container.clock.now()
    try:
        new = passkeys.finish_registration(
            container.cache,
            rp,
            ceremony=body.ceremony,
            username=user.username,
            credential=body.credential,
        )
    except passkeys.PasskeyError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    with container.db.session() as s:
        row = UserRepository(s).get(user.username)
        _require_verified_session(s, row, user)
        repo = PasskeyRepository(s)
        if repo.by_credential(new.credential_id) is not None:
            raise HTTPException(status.HTTP_409_CONFLICT, "This passkey is already registered.")
        first_factor = not has_second_factor(s, row)
        passkey = Passkey(
            user_id=row.id,
            credential_id=new.credential_id,
            public_key=new.public_key,
            sign_count=new.sign_count,
            transports=new.transports,
            rp_id=new.rp_id,
            name=body.name,
            backed_up=new.backed_up,
            created_at=now,
        )
        s.add(passkey)
        s.flush()
        audit = AuditRepository(s)
        audit.record(
            user.username,
            "auth.passkey_added",
            now,
            "user",
            user.username,
            {"passkey_id": passkey.id, "name": body.name, "synced": new.backed_up},
        )
        codes = None
        if first_factor:
            # Like enabling an authenticator: older password-only sessions end,
            # recovery codes are issued, and this browser gets a two-factor session.
            row.token_version += 1
            codes = recovery_codes.rotate(s, row.id, now)
            audit.record(
                user.username,
                "auth.mfa_recovery_rotated",
                now,
                "user",
                user.username,
                {
                    "reason": "Generate one-use recovery codes with the first passkey.",
                    "count": len(codes),
                },
            )
            if request.state.cookie_authenticated:
                _browser_response(
                    response,
                    _issue_token(
                        container,
                        user.username,
                        Role(row.role),
                        row.token_version,
                        True,
                        False,
                        ["pwd", "hwk"],
                    ),
                    user.username,
                    container,
                )
        return PasskeyAdded(passkey=PasskeyOut.model_validate(passkey), recovery_codes=codes)


@router.post("/{passkey_id}/remove", response_model=list[PasskeyOut])
def remove(
    passkey_id: int,
    body: PasskeyRemove,
    request: Request,
    response: Response,
    user: CurrentUser = Depends(get_current_user),
    container: AppContainer = Depends(get_container),
):
    """Remove one of your passkeys: needs your password. Signs out other sessions."""
    now = container.clock.now()
    with container.db.session() as s:
        row = UserRepository(s).get(user.username)
        audit = AuditRepository(s)
        _require_verified_session(s, row, user)
        if row.failed_login_count >= MAX_FAILED_LOGINS:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "account is locked")
        repo = PasskeyRepository(s)
        passkey = next((p for p in repo.for_user(row.id) if p.id == passkey_id), None)
        if passkey is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "passkey not found")
        if not verify_password(body.password, row.password_hash):
            row.failed_login_count += 1
            audit.record(
                user.username,
                "auth.passkey_remove_refused",
                now,
                "user",
                user.username,
                {"reason": "bad_password", "failed_count": row.failed_login_count},
            )
            s.commit()
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "current password is incorrect")
        name = passkey.name
        s.delete(passkey)
        s.flush()
        row.failed_login_count = 0
        row.token_version += 1
        still_protected = has_second_factor(s, row)
        if not still_protected:
            recovery_codes.discard(s, row.id)
        audit.record(
            user.username,
            "auth.passkey_removed",
            now,
            "user",
            user.username,
            {"passkey_id": passkey_id, "name": name, "second_factor_left": still_protected},
        )
        if request.state.cookie_authenticated:
            _browser_response(
                response,
                _issue_token(
                    container,
                    user.username,
                    Role(row.role),
                    row.token_version,
                    user.mfa and still_protected,
                    False,
                ),
                user.username,
                container,
            )
        return [PasskeyOut.model_validate(p) for p in repo.for_user(row.id)]


@router.post("/login/options", response_model=PasskeyOptions)
def login_options(request: Request, container: AppContainer = Depends(get_container)):
    require_login_origin(request)
    ceremony, options = passkeys.start_authentication(container.cache, _rp(request))
    return PasskeyOptions(ceremony=ceremony, options=options)


@router.post("/session", response_model=BrowserSession)
def passkey_session(
    body: PasskeyLogin,
    request: Request,
    response: Response,
    container: AppContainer = Depends(get_container),
):
    """Sign in with a passkey. Browser sessions only: cookies, never a bearer token."""
    require_login_origin(request)
    rp = _rp(request)
    now = container.clock.now()
    settings = container.settings
    throttle = LoginThrottle(
        container.cache,
        per_ip=settings.login_attempts_per_ip,
        per_user=settings.login_failures_per_user,
        window_seconds=settings.login_window_seconds,
    )
    client = request.client.host if request.client else "unknown"
    try:
        credential_id = passkeys.credential_id_of(body.credential)
    except passkeys.PasskeyError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    refused = HTTPException(
        status.HTTP_401_UNAUTHORIZED,
        "This passkey was not accepted. Sign in with your password instead.",
        headers={"WWW-Authenticate": "Bearer"},
    )
    with container.db.session() as s:
        passkey = PasskeyRepository(s).by_credential(credential_id)
        user = s.get(User, passkey.user_id) if passkey else None
        username = user.username if user is not None else ""
        wait = throttle.check(client, username)
        if wait is not None:
            raise HTTPException(
                status.HTTP_429_TOO_MANY_REQUESTS,
                "too many login attempts; try again later",
                headers={"Retry-After": str(wait)},
            )
        audit = AuditRepository(s)
        reason = None
        if passkey is None or user is None:
            reason = "unknown_passkey"
        elif not user.is_active:
            reason = "inactive"
        elif user.failed_login_count >= MAX_FAILED_LOGINS:
            reason = "locked"
        elif (handle := passkeys.user_handle_of(body.credential)) is not None and (
            handle != user.webauthn_user_id
        ):
            reason = "wrong_user_handle"
        else:
            try:
                count = passkeys.finish_authentication(
                    container.cache,
                    rp,
                    ceremony=body.ceremony,
                    credential=body.credential,
                    public_key=passkey.public_key,
                    sign_count=passkey.sign_count,
                    stored_rp_id=passkey.rp_id,
                )
            except passkeys.PasskeyError:
                user.failed_login_count += 1
                reason = "bad_passkey"
            else:
                passkey.sign_count, passkey.last_used_at = count, now
        if reason is not None:
            subject = username or "unknown"
            audit.record(
                subject,
                "auth.login_failed",
                now,
                "user",
                subject,
                {"reason": reason, "method": "passkey"},
            )
            s.commit()
            if username:
                throttle.failed(username)
            raise refused
        assert user is not None and passkey is not None
        user.failed_login_count = 0
        user.last_login_at = now
        role, version = Role(user.role), user.token_version
        must_change = bool(user.must_change_password)
        audit.record(
            user.username,
            "auth.login",
            now,
            "user",
            user.username,
            {"mfa": True, "method": "passkey", "passkey_id": passkey.id},
        )
    throttle.succeeded(username)
    issued = _issue_token(container, username, role, version, True, must_change, PASSKEY_AMR)
    return _browser_response(response, issued, username, container)
