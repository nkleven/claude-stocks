"""Authentication (OAuth2 password flow -> JWT) and user administration."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Form, HTTPException, Request, Response, status
from fastapi.security import OAuth2PasswordRequestForm
from sqlalchemy import select

from backend.api.browser_session import (
    SESSION_COOKIE,
    clear_cookies,
    require_login_origin,
    set_cookies,
)
from backend.api.deps import (
    CurrentUser,
    get_container,
    get_current_user,
    get_user_pending_password_change,
    require_admin,
    revoked_token_key,
)
from backend.api.schemas import (
    BrowserSession,
    MfaCode,
    MfaDisable,
    MfaEnabledOut,
    MfaSetupOut,
    PasswordChange,
    RecoveryCodesOut,
    TokenResponse,
    UserCreate,
    UserOut,
    UserReasonRequest,
    UserRoleChange,
)
from backend.api.throttle import LoginThrottle
from backend.container import AppContainer
from backend.core import recovery_codes, totp
from backend.core.enums import Role, TradingMode
from backend.core.security import (
    DEFAULT_ADMIN_PASSWORD,
    create_access_token,
    hash_password,
    needs_rehash,
    validate_password_strength,
    verify_password,
)
from backend.core.vault import VaultError
from backend.database.models import User
from backend.database.repositories.system import (
    AuditRepository,
    PasskeyRepository,
    UserRepository,
    has_second_factor,
)

router = APIRouter(prefix="/api/v1", tags=["auth"])

MAX_FAILED_LOGINS = 10
# Verifying against a real hash for unknown users keeps response timing uniform.
_DUMMY_HASH = hash_password("dummy-password-for-timing-1A!")


@router.post("/auth/session", response_model=BrowserSession)
@router.post("/auth/token", response_model=TokenResponse)
def login(
    request: Request,
    response: Response,
    form: OAuth2PasswordRequestForm = Depends(),
    otp: str | None = Form(default=None, max_length=8),
    recovery_code: str | None = Form(default=None, max_length=64),
    container: AppContainer = Depends(get_container),
) -> TokenResponse | BrowserSession:
    """MFA login accepts a current ``otp`` or one-use ``recovery_code``. An account
    with only passkeys needs a recovery code here, or signs in with the passkey
    (``/auth/passkeys/session``). Browser sessions receive secure cookies and
    metadata, not a bearer token."""
    browser = request.url.path.endswith("/auth/session")
    if browser:
        require_login_origin(request)
    if otp and recovery_code:
        raise HTTPException(422, "Use an authenticator code or a recovery code, not both.")
    now = container.clock.now()
    settings = container.settings
    throttle = LoginThrottle(
        container.cache,
        per_ip=settings.login_attempts_per_ip,
        per_user=settings.login_failures_per_user,
        window_seconds=settings.login_window_seconds,
    )
    client = request.client.host if request.client else "unknown"
    wait = throttle.check(client, form.username)
    if wait is not None:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="too many login attempts; try again later",
            headers={"Retry-After": str(wait)},
        )
    failure = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="incorrect username or password",
        headers={"WWW-Authenticate": "Bearer"},
    )
    with container.db.session() as s:
        users = UserRepository(s)
        audit = AuditRepository(s)
        user = users.get(form.username)
        if user is None:
            verify_password(form.password, _DUMMY_HASH)
            audit.record(
                form.username[:64],
                "auth.login_failed",
                now,
                "user",
                form.username[:64],
                {"reason": "unknown_user"},
            )
            reason = "unknown_user"
        elif not user.is_active:
            reason = "inactive"
        elif user.failed_login_count >= MAX_FAILED_LOGINS:
            reason = "locked"
        elif not verify_password(form.password, user.password_hash):
            user.failed_login_count += 1
            reason = "bad_password"
        elif (second := has_second_factor(s, user)) and not (otp or recovery_code):
            reason = "mfa_required"
        elif second and recovery_code:
            if recovery_codes.consume(s, user.id, recovery_code, now):
                user.token_version += 1
                reason = None
                audit.record(
                    user.username,
                    "auth.mfa_recovery_used",
                    now,
                    "user",
                    user.username,
                    {
                        "reason": "Sign in with a one-use recovery code.",
                        "remaining": recovery_codes.remaining(s, user.id),
                    },
                )
            else:
                user.failed_login_count += 1
                reason = "bad_recovery_code"
        elif user.mfa_enabled:
            try:
                seed = _mfa_secret(container, user)
            except VaultError:
                # Fail closed: an unreadable seed (key changed) never lets anyone in.
                seed = None
            step = (
                totp.verify(seed, otp or "", now, last_step=user.mfa_last_step)
                if seed is not None
                else None
            )
            if seed is None:
                reason = "mfa_unavailable"
            elif step is None:
                user.failed_login_count += 1
                reason = "bad_otp"
            else:
                user.mfa_last_step = step
                reason = None
        elif second:
            # Passkeys only: there is no authenticator code that could match.
            user.failed_login_count += 1
            reason = "bad_otp"
        else:
            reason = None
        if reason is not None:
            if user is not None:
                audit.record(
                    user.username,
                    "auth.login_failed",
                    now,
                    "user",
                    user.username,
                    {"reason": reason, "failed_count": user.failed_login_count},
                )
            # Commit the failure count/audit before refusing.
            s.commit()
            if reason == "mfa_required":
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="mfa_required",
                    headers={"WWW-Authenticate": "Bearer"},
                )
            throttle.failed(form.username)
            raise failure
        assert user is not None
        if needs_rehash(user.password_hash):
            user.password_hash = hash_password(form.password)
        user.failed_login_count = 0
        user.last_login_at = now
        role = Role(user.role)
        mfa = has_second_factor(s, user)  # passed: a code, recovery code or none needed
        version = user.token_version
        must_change = bool(user.must_change_password)
        audit.record(
            user.username,
            "auth.login",
            now,
            "user",
            user.username,
            {"mfa": mfa, "password_change_required": must_change},
        )
    throttle.succeeded(form.username)
    issued = _issue_token(container, user.username, role, version, mfa, must_change)
    return _browser_response(response, issued, user.username, container) if browser else issued


def _browser_response(
    response: Response, issued: TokenResponse, username: str, container: AppContainer
) -> BrowserSession:
    set_cookies(response, issued.access_token, container.settings.effective_jwt_secret())
    return BrowserSession(
        username=username,
        expires_at=issued.expires_at,
        role=issued.role,
        mfa=issued.mfa,
        password_change_required=issued.password_change_required,
    )


@router.get("/auth/session", response_model=BrowserSession)
def browser_session(
    request: Request,
    response: Response,
    user: CurrentUser = Depends(get_user_pending_password_change),
    container: AppContainer = Depends(get_container),
):
    if request.state.cookie_authenticated:
        set_cookies(
            response, request.cookies[SESSION_COOKIE], container.settings.effective_jwt_secret()
        )
    with container.db.session() as s:
        row = UserRepository(s).get(user.username)
        return BrowserSession(
            username=user.username,
            role=user.role,
            mfa=user.mfa,
            expires_at=user.expires_at,
            password_change_required=row.must_change_password,
        )


def _issue_token(
    container: AppContainer,
    username: str,
    role: Role,
    version: int,
    mfa: bool,
    must_change: bool,
    amr: list[str] | None = None,
) -> TokenResponse:
    token, claims = create_access_token(
        username,
        role,
        container.settings.effective_jwt_secret(),
        container.settings.access_token_minutes,
        container.settings.jwt_algorithm,
        container.clock,
        version=version,
        mfa=mfa,
        amr=amr,
    )
    return TokenResponse(
        access_token=token,
        expires_at=claims.expires_at,
        role=role,
        mfa=claims.mfa,
        password_change_required=must_change,
    )


@router.post("/auth/password", response_model=TokenResponse | BrowserSession)
def change_password(
    body: PasswordChange,
    request: Request,
    response: Response,
    user: CurrentUser = Depends(get_user_pending_password_change),
    container: AppContainer = Depends(get_container),
) -> TokenResponse | BrowserSession:
    """Change your own password (required after signing in with the default one).
    Old sessions are revoked; browser cookies renew without returning a JWT."""
    now = container.clock.now()
    with container.db.session() as s:
        row = UserRepository(s).get(user.username)
        audit = AuditRepository(s)
        if row.failed_login_count >= MAX_FAILED_LOGINS:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "account is locked")
        if not verify_password(body.current_password, row.password_hash):
            # Counts toward the lockout like a failed login.
            row.failed_login_count += 1
            audit.record(
                user.username,
                "auth.password_change_refused",
                now,
                "user",
                user.username,
                {"reason": "bad_password", "failed_count": row.failed_login_count},
            )
            s.commit()
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "current password is incorrect")
        problem = None
        if body.new_password == body.current_password:
            problem = "the new password must differ from the current one"
        elif body.new_password == DEFAULT_ADMIN_PASSWORD:
            problem = "the documented default password cannot be used"
        else:
            try:
                validate_password_strength(body.new_password)
            except ValueError as exc:
                problem = str(exc)
        if problem is not None:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, problem)
        row.password_hash = hash_password(body.new_password)
        row.must_change_password = False
        row.failed_login_count = 0
        row.token_version += 1
        role, version = Role(row.role), row.token_version
        audit.record(user.username, "auth.password_changed", now, "user", user.username)
    issued = _issue_token(container, user.username, role, version, user.mfa, False)
    return (
        _browser_response(response, issued, user.username, container)
        if request.state.cookie_authenticated
        else issued
    )


MFA_PURPOSE = "mfa:{username}"


def _mfa_secret(container: AppContainer, user) -> str:
    return container.vault.decrypt(
        user.mfa_secret_enc or "", MFA_PURPOSE.format(username=user.username)
    )


@router.post("/auth/mfa/setup", response_model=MfaSetupOut)
def mfa_setup(
    user: CurrentUser = Depends(get_current_user),
    container: AppContainer = Depends(get_container),
):
    """Start enrolment: a new secret (shown once). MFA is enabled only after a
    valid code is confirmed with /auth/mfa/enable."""
    now = container.clock.now()
    with container.db.session() as s:
        row = UserRepository(s).get(user.username)
        if row.mfa_enabled:
            raise HTTPException(status.HTTP_409_CONFLICT, "MFA is already enabled")
        secret = totp.new_secret()
        row.mfa_secret_enc = container.vault.encrypt(
            secret, MFA_PURPOSE.format(username=row.username)
        )
        row.mfa_last_step = None
        AuditRepository(s).record(
            user.username, "auth.mfa_setup_started", now, "user", user.username
        )
    uri = totp.provisioning_uri(secret, user.username, container.settings.app_name)
    return MfaSetupOut(secret=secret, provisioning_uri=uri, qr_code=totp.qr_code(uri))


@router.post("/auth/mfa/enable", response_model=MfaEnabledOut)
def mfa_enable(
    body: MfaCode,
    request: Request,
    response: Response,
    user: CurrentUser = Depends(get_current_user),
    container: AppContainer = Depends(get_container),
):
    """Confirm enrolment, revoke old sessions, renew browser cookies and show recovery codes."""
    now = container.clock.now()
    with container.db.session() as s:
        row = UserRepository(s).get(user.username)
        if row.mfa_enabled:
            raise HTTPException(status.HTTP_409_CONFLICT, "MFA is already enabled")
        if not row.mfa_secret_enc:
            raise HTTPException(status.HTTP_409_CONFLICT, "start with /auth/mfa/setup")
        step = totp.verify(_mfa_secret(container, row), body.code, now)
        if step is None:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "invalid code")
        row.mfa_enabled, row.mfa_last_step = True, step
        row.token_version += 1
        codes = recovery_codes.rotate(s, row.id, now)
        AuditRepository(s).record(user.username, "auth.mfa_enabled", now, "user", user.username)
        AuditRepository(s).record(
            user.username,
            "auth.mfa_recovery_rotated",
            now,
            "user",
            user.username,
            {
                "reason": "Generate one-use recovery codes during MFA enrollment.",
                "count": len(codes),
            },
        )
        if request.state.cookie_authenticated:
            _browser_response(
                response,
                _issue_token(
                    container, user.username, Role(row.role), row.token_version, True, False
                ),
                user.username,
                container,
            )
        return MfaEnabledOut(**UserOut.model_validate(row).model_dump(), recovery_codes=codes)


@router.post("/auth/mfa/disable", response_model=UserOut)
def mfa_disable(
    body: MfaDisable,
    request: Request,
    response: Response,
    user: CurrentUser = Depends(get_current_user),
    container: AppContainer = Depends(get_container),
):
    """Turn MFA off: needs the password and a current code. Revokes tokens."""
    now = container.clock.now()
    with container.db.session() as s:
        row = UserRepository(s).get(user.username)
        if not row.mfa_enabled:
            raise HTTPException(status.HTTP_409_CONFLICT, "MFA is not enabled")
        if row.failed_login_count >= MAX_FAILED_LOGINS:
            raise HTTPException(403, "account is locked")
        password_ok = verify_password(body.password, row.password_hash)
        code_ok = False
        if password_ok:
            try:
                code_ok = (
                    totp.verify(
                        _mfa_secret(container, row), body.code, now, last_step=row.mfa_last_step
                    )
                    is not None
                )
            except VaultError:
                code_ok = False
            if not code_ok:
                code_ok = recovery_codes.consume(s, row.id, body.code, now)
        if not code_ok:
            row.failed_login_count += 1
            AuditRepository(s).record(
                user.username,
                "auth.mfa_disable_refused",
                now,
                "user",
                user.username,
                {"reason": "The current password and second factor were not verified."},
            )
            s.commit()
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "invalid password or code")
        row.mfa_enabled, row.mfa_secret_enc, row.mfa_last_step = False, None, None
        row.failed_login_count = 0
        row.token_version += 1
        if not has_second_factor(s, row):
            # Passkeys remain? Then their recovery codes stay valid.
            recovery_codes.discard(s, row.id)
        AuditRepository(s).record(user.username, "auth.mfa_disabled", now, "user", user.username)
        if request.state.cookie_authenticated:
            _browser_response(
                response,
                _issue_token(
                    container, user.username, Role(row.role), row.token_version, False, False
                ),
                user.username,
                container,
            )
        return UserOut.model_validate(row)


@router.post("/auth/logout", status_code=status.HTTP_204_NO_CONTENT)
def logout(
    response: Response,
    user: CurrentUser = Depends(get_user_pending_password_change),
    container: AppContainer = Depends(get_container),
) -> None:
    """Sign out this session only; other browsers and bearer clients stay signed in.

    The token is revoked by id until it expires. That revocation lives in the shared
    cache: if the cache is unavailable, the cleared cookie still ends the browser
    session, and /auth/logout-all remains the way to revoke every token.
    """
    now = container.clock.now()
    remaining = (user.expires_at - now).total_seconds()
    if user.token_id and remaining > 0:
        container.cache.set(revoked_token_key(user.token_id), "1", remaining + 60)
    with container.db.session() as s:
        AuditRepository(s).record(user.username, "auth.logout", now, "user", user.username)
    clear_cookies(response)


@router.post("/auth/logout-all", status_code=status.HTTP_204_NO_CONTENT)
def logout_all(
    response: Response,
    user: CurrentUser = Depends(get_user_pending_password_change),
    container: AppContainer = Depends(get_container),
) -> None:
    """Revoke every token this user holds (including the one making the call)."""
    now = container.clock.now()
    with container.db.session() as s:
        UserRepository(s).get(user.username).token_version += 1
        AuditRepository(s).record(user.username, "auth.logout_all", now, "user", user.username)
    clear_cookies(response)


@router.get("/auth/me", response_model=UserOut)
def me(
    user: CurrentUser = Depends(get_user_pending_password_change),
    container: AppContainer = Depends(get_container),
):
    with container.db.session() as s:
        return UserOut.model_validate(UserRepository(s).get(user.username))


@router.get("/users", response_model=list[UserOut])
def list_users(
    _: CurrentUser = Depends(require_admin), container: AppContainer = Depends(get_container)
):
    with container.db.session() as s:
        return [UserOut.model_validate(u) for u in UserRepository(s).list()]


@router.post("/users", response_model=UserOut, status_code=status.HTTP_201_CREATED)
def create_user(
    body: UserCreate,
    admin: CurrentUser = Depends(require_admin),
    container: AppContainer = Depends(get_container),
):
    try:
        validate_password_strength(body.password)
    except ValueError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from None
    now = container.clock.now()
    with container.db.session() as s:
        users = UserRepository(s)
        if users.get(body.username) is not None:
            raise HTTPException(status.HTTP_409_CONFLICT, "username already exists")
        user = users.create(
            body.username,
            hash_password(body.password),
            body.role,
            now,
            body.email,
        )
        user.must_change_password = body.must_change_password
        AuditRepository(s).record(
            admin.username,
            "user.created",
            now,
            "user",
            body.username,
            {"role": body.role.value, "reason": body.reason},
        )
        return UserOut.model_validate(user)


@router.post("/users/{username}/unlock", response_model=UserOut)
def unlock_user(
    username: str,
    body: UserReasonRequest | None = None,
    admin: CurrentUser = Depends(require_admin),
    container: AppContainer = Depends(get_container),
):
    now = container.clock.now()
    with container.db.session() as s:
        user = UserRepository(s).get(username)
        if user is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "user not found")
        user.failed_login_count = 0
        AuditRepository(s).record(
            admin.username,
            "user.unlocked",
            now,
            "user",
            username,
            {"reason": body.reason if body else "Administrator unlocked this account."},
        )
        return UserOut.model_validate(user)


@router.post("/users/{username}/role", response_model=UserOut)
def change_user_role(
    username: str,
    body: UserRoleChange,
    admin: CurrentUser = Depends(require_admin),
    container: AppContainer = Depends(get_container),
):
    if container.settings.trading_mode is not TradingMode.PAPER:
        raise HTTPException(409, "Role changes from this paper app are unavailable in live mode.")
    if username == admin.username:
        raise HTTPException(409, "Ask another administrator to change your role.")
    now = container.clock.now()
    with container.db.session() as s:
        # Serialize administrator changes before rechecking the actor: concurrent
        # requests must not demote one another after either actor loses authority.
        admins = list(
            s.scalars(
                select(User)
                .where(User.role == Role.ADMIN, User.is_active.is_(True))
                .order_by(User.id)
                .with_for_update()
            )
        )
        actor = UserRepository(s).get(admin.username)
        if actor is None or actor.role != Role.ADMIN or not actor.is_active:
            raise HTTPException(403, "Your administrator access changed. Sign in again.")
        target = UserRepository(s).get(username)
        if target is None:
            raise HTTPException(404, "User not found.")
        if target.role == body.role:
            raise HTTPException(409, "This user already has that role. Refresh the user list.")
        if target.role == Role.ADMIN and target.is_active and len(admins) <= 1:
            raise HTTPException(409, "At least one active administrator must remain.")
        before = Role(target.role)
        target.role = body.role
        target.token_version += 1
        AuditRepository(s).record(
            admin.username,
            "user.role_changed",
            now,
            "user",
            username,
            {"from": before.value, "to": body.role.value, "reason": body.reason},
        )
        return UserOut.model_validate(target)


@router.post("/users/{username}/mfa/reset", response_model=UserOut)
def reset_user_mfa(
    username: str,
    admin: CurrentUser = Depends(require_admin),
    container: AppContainer = Depends(get_container),
):
    """Lost second factors: an administrator removes the user's authenticator,
    passkeys and recovery codes, and revokes their tokens. The user enrols again."""
    now = container.clock.now()
    with container.db.session() as s:
        user = UserRepository(s).get(username)
        if user is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "user not found")
        user.mfa_enabled, user.mfa_secret_enc, user.mfa_last_step = False, None, None
        user.token_version += 1
        recovery_codes.discard(s, user.id)
        removed = 0
        for passkey in PasskeyRepository(s).for_user(user.id):
            s.delete(passkey)
            removed += 1
        AuditRepository(s).record(
            admin.username, "user.mfa_reset", now, "user", username, {"passkeys_removed": removed}
        )
        return UserOut.model_validate(user)


@router.post("/auth/mfa/recovery-codes", response_model=RecoveryCodesOut)
def regenerate_recovery_codes(
    body: MfaDisable,
    user: CurrentUser = Depends(get_current_user),
    container: AppContainer = Depends(get_container),
):
    now = container.clock.now()
    with container.db.session() as s:
        row = UserRepository(s).get(user.username)
        if row.failed_login_count >= MAX_FAILED_LOGINS:
            raise HTTPException(403, "account is locked")
        if not row.mfa_enabled or not verify_password(body.password, row.password_hash):
            row.failed_login_count += 1
            AuditRepository(s).record(
                user.username,
                "auth.mfa_recovery_rotation_refused",
                now,
                "user",
                user.username,
                {"reason": "MFA is unavailable or the current password was not verified."},
            )
            s.commit()
            raise HTTPException(
                400, "MFA, the current password and an authenticator code are required."
            )
        try:
            step = totp.verify(
                _mfa_secret(container, row), body.code, now, last_step=row.mfa_last_step
            )
        except VaultError:
            AuditRepository(s).record(
                user.username,
                "auth.mfa_recovery_rotation_refused",
                now,
                "user",
                user.username,
                {"reason": "The encrypted authenticator seed is unavailable."},
            )
            s.commit()
            raise HTTPException(
                409, "Authenticator unavailable. Use saved recovery codes or ask an administrator."
            ) from None
        if step is None:
            row.failed_login_count += 1
            AuditRepository(s).record(
                user.username,
                "auth.mfa_recovery_rotation_refused",
                now,
                "user",
                user.username,
                {"reason": "A fresh authenticator code was not verified."},
            )
            s.commit()
            raise HTTPException(400, "A fresh authenticator code is required.")
        row.mfa_last_step = step
        row.failed_login_count = 0
        codes = recovery_codes.rotate(s, row.id, now)
        AuditRepository(s).record(
            user.username,
            "auth.mfa_recovery_rotated",
            now,
            "user",
            user.username,
            {"reason": "Operator replaced the one-use recovery codes.", "count": len(codes)},
        )
        return RecoveryCodesOut(recovery_codes=codes)
