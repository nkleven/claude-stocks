"""Authentication (OAuth2 password flow -> JWT) and user administration."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.security import OAuth2PasswordRequestForm

from backend.api.deps import CurrentUser, get_container, get_current_user, require_admin
from backend.api.schemas import TokenResponse, UserCreate, UserOut
from backend.api.throttle import LoginThrottle
from backend.container import AppContainer
from backend.core.enums import Role
from backend.core.security import (
    create_access_token,
    hash_password,
    needs_rehash,
    validate_password_strength,
    verify_password,
)
from backend.database.repositories.system import AuditRepository, UserRepository

router = APIRouter(prefix="/api/v1", tags=["auth"])

MAX_FAILED_LOGINS = 10
# Verifying against a real hash for unknown users keeps response timing uniform.
_DUMMY_HASH = hash_password("dummy-password-for-timing-1A!")


@router.post("/auth/token", response_model=TokenResponse)
def login(
    request: Request,
    form: OAuth2PasswordRequestForm = Depends(),
    container: AppContainer = Depends(get_container),
) -> TokenResponse:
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
            throttle.failed(form.username)
            raise failure
        assert user is not None
        if needs_rehash(user.password_hash):
            user.password_hash = hash_password(form.password)
        user.failed_login_count = 0
        user.last_login_at = now
        role = Role(user.role)
        audit.record(user.username, "auth.login", now, "user", user.username)
    throttle.succeeded(form.username)
    token, claims = create_access_token(
        user.username,
        role,
        container.settings.effective_jwt_secret(),
        container.settings.access_token_minutes,
        container.settings.jwt_algorithm,
        container.clock,
    )
    return TokenResponse(access_token=token, expires_at=claims.expires_at, role=role)


@router.get("/auth/me", response_model=UserOut)
def me(
    user: CurrentUser = Depends(get_current_user),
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
