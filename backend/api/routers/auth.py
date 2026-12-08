"""Authentication (OAuth2 password flow -> JWT) and user administration."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Form, HTTPException, Request, status
from fastapi.security import OAuth2PasswordRequestForm

from backend.api.deps import (
    CurrentUser,
    get_container,
    get_current_user,
    get_user_pending_password_change,
    require_admin,
)
from backend.api.schemas import (
    MfaCode,
    MfaDisable,
    MfaSetupOut,
    PasswordChange,
    TokenResponse,
    UserCreate,
    UserOut,
)
from backend.api.throttle import LoginThrottle
from backend.container import AppContainer
from backend.core import totp
from backend.core.enums import Role
from backend.core.security import (
    DEFAULT_ADMIN_PASSWORD,
    create_access_token,
    hash_password,
    needs_rehash,
    validate_password_strength,
    verify_password,
)
from backend.core.vault import VaultError
from backend.database.repositories.system import AuditRepository, UserRepository

router = APIRouter(prefix="/api/v1", tags=["auth"])

MAX_FAILED_LOGINS = 10
# Verifying against a real hash for unknown users keeps response timing uniform.
_DUMMY_HASH = hash_password("dummy-password-for-timing-1A!")


@router.post("/auth/token", response_model=TokenResponse)
def login(
    request: Request,
    form: OAuth2PasswordRequestForm = Depends(),
    otp: str | None = Form(default=None, max_length=8),
    container: AppContainer = Depends(get_container),
) -> TokenResponse:
    """Password login; a user with MFA enabled also sends ``otp`` (the current
    authenticator code). Without it the answer is 401 ``mfa_required``."""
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
        elif user.mfa_enabled and not otp:
            reason = "mfa_required"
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
        mfa = bool(user.mfa_enabled)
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
    return _issue_token(container, user.username, role, version, mfa, must_change)


def _issue_token(
    container: AppContainer, username: str, role: Role, version: int, mfa: bool, must_change: bool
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
    )
    return TokenResponse(
        access_token=token,
        expires_at=claims.expires_at,
        role=role,
        mfa=mfa,
        password_change_required=must_change,
    )


@router.post("/auth/password", response_model=TokenResponse)
def change_password(
    body: PasswordChange,
    user: CurrentUser = Depends(get_user_pending_password_change),
    container: AppContainer = Depends(get_container),
) -> TokenResponse:
    """Change your own password (required after signing in with the default one).
    Every token issued before is revoked; the answer carries a new one."""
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
    return _issue_token(container, user.username, role, version, user.mfa, False)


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
    return MfaSetupOut(
        secret=secret,
        provisioning_uri=totp.provisioning_uri(secret, user.username, container.settings.app_name),
    )


@router.post("/auth/mfa/enable", response_model=UserOut)
def mfa_enable(
    body: MfaCode,
    user: CurrentUser = Depends(get_current_user),
    container: AppContainer = Depends(get_container),
):
    """Confirm enrolment with a current code. Existing tokens are revoked: log in
    again with the code to get an MFA session."""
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
        AuditRepository(s).record(user.username, "auth.mfa_enabled", now, "user", user.username)
        return UserOut.model_validate(row)


@router.post("/auth/mfa/disable", response_model=UserOut)
def mfa_disable(
    body: MfaDisable,
    user: CurrentUser = Depends(get_current_user),
    container: AppContainer = Depends(get_container),
):
    """Turn MFA off: needs the password and a current code. Revokes tokens."""
    now = container.clock.now()
    with container.db.session() as s:
        row = UserRepository(s).get(user.username)
        if not row.mfa_enabled:
            raise HTTPException(status.HTTP_409_CONFLICT, "MFA is not enabled")
        ok = (
            verify_password(body.password, row.password_hash)
            and totp.verify(
                _mfa_secret(container, row), body.code, now, last_step=row.mfa_last_step
            )
            is not None
        )
        if not ok:
            AuditRepository(s).record(
                user.username, "auth.mfa_disable_refused", now, "user", user.username
            )
            s.commit()
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "invalid password or code")
        row.mfa_enabled, row.mfa_secret_enc, row.mfa_last_step = False, None, None
        row.token_version += 1
        AuditRepository(s).record(user.username, "auth.mfa_disabled", now, "user", user.username)
        return UserOut.model_validate(row)


@router.post("/auth/logout-all", status_code=status.HTTP_204_NO_CONTENT)
def logout_all(
    user: CurrentUser = Depends(get_user_pending_password_change),
    container: AppContainer = Depends(get_container),
) -> None:
    """Revoke every token this user holds (including the one making the call)."""
    now = container.clock.now()
    with container.db.session() as s:
        UserRepository(s).get(user.username).token_version += 1
        AuditRepository(s).record(user.username, "auth.logout_all", now, "user", user.username)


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
        user = users.create(body.username, hash_password(body.password), body.role, now, body.email)
        AuditRepository(s).record(
            admin.username, "user.created", now, "user", body.username, {"role": body.role.value}
        )
        return UserOut.model_validate(user)


@router.post("/users/{username}/unlock", response_model=UserOut)
def unlock_user(
    username: str,
    admin: CurrentUser = Depends(require_admin),
    container: AppContainer = Depends(get_container),
):
    now = container.clock.now()
    with container.db.session() as s:
        user = UserRepository(s).get(username)
        if user is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "user not found")
        user.failed_login_count = 0
        AuditRepository(s).record(admin.username, "user.unlocked", now, "user", username)
        return UserOut.model_validate(user)


@router.post("/users/{username}/mfa/reset", response_model=UserOut)
def reset_user_mfa(
    username: str,
    admin: CurrentUser = Depends(require_admin),
    container: AppContainer = Depends(get_container),
):
    """Lost authenticator: an administrator removes the user's MFA and revokes
    their tokens. The user must enrol again."""
    now = container.clock.now()
    with container.db.session() as s:
        user = UserRepository(s).get(username)
        if user is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "user not found")
        user.mfa_enabled, user.mfa_secret_enc, user.mfa_last_step = False, None, None
        user.token_version += 1
        AuditRepository(s).record(admin.username, "user.mfa_reset", now, "user", username)
        return UserOut.model_validate(user)
