"""FastAPI dependencies: container access, authentication and role checks."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import OAuth2PasswordBearer

from backend.api.browser_session import credential
from backend.api.throttle import ApiThrottle
from backend.container import AppContainer
from backend.core.enums import Role
from backend.core.errors import AuthenticationError
from backend.core.security import decode_access_token
from backend.database.repositories.system import UserRepository

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/api/v1/auth/token", auto_error=False)


@dataclass(frozen=True)
class CurrentUser:
    username: str
    role: Role
    mfa: bool  # this session passed a second factor
    expires_at: datetime
    token_id: str = ""  # jti, for revoking just this session on sign-out


def revoked_token_key(token_id: str) -> str:
    return f"auth:revoked:{token_id}"


def get_container(request: Request) -> AppContainer:
    if request.url.path in ("/health", "/ready"):
        return request.app.state.container
    container = request.app.state.paper_runtime.refresh()
    request.app.state.container = container
    return container


PASSWORD_CHANGE_REQUIRED = "password_change_required"  # noqa: S105 - error code


def _authenticate(token: str, container: AppContainer, *, allow_pending: bool) -> CurrentUser:
    unauthorized = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="invalid or expired credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )
    settings = container.settings
    try:
        claims = decode_access_token(
            token, settings.effective_jwt_secret(), settings.jwt_algorithm, container.clock
        )
    except AuthenticationError:
        raise unauthorized from None
    if container.cache.get(revoked_token_key(claims.token_id)) is not None:
        raise unauthorized  # this one session signed out
    # The user must still exist and be active; role comes from the database, not the
    # token, so demotions and deactivations take effect immediately.
    with container.db.session() as s:
        user = UserRepository(s).get(claims.subject)
        if user is None or not user.is_active or claims.version != user.token_version:
            raise unauthorized  # revoked: logout everywhere, password change, MFA reset
        if user.must_change_password and not allow_pending:
            # Signed in with a one-time/default password: nothing but a password change.
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN, detail=PASSWORD_CHANGE_REQUIRED
            )
        return CurrentUser(
            user.username, Role(user.role), claims.mfa, claims.expires_at, claims.token_id
        )


def get_current_user(
    request: Request,
    token: str | None = Depends(oauth2_scheme),
    container: AppContainer = Depends(get_container),
) -> CurrentUser:
    """The signed-in user; refused (403) while they must change their password."""
    user = _authenticate(
        credential(request, token, container.settings.effective_jwt_secret()),
        container,
        allow_pending=False,
    )
    ApiThrottle(container.cache, container.settings).user(request, user.username)
    return user


def get_user_pending_password_change(
    request: Request,
    token: str | None = Depends(oauth2_scheme),
    container: AppContainer = Depends(get_container),
) -> CurrentUser:
    """Like get_current_user, but also accepts a user who must change their password.
    Only for /auth/me, /auth/session, /auth/password, /auth/logout(-all) and read-only
    /setup."""
    user = _authenticate(
        credential(request, token, container.settings.effective_jwt_secret()),
        container,
        allow_pending=True,
    )
    ApiThrottle(container.cache, container.settings).user(request, user.username)
    return user


def require_role(required: Role) -> Callable[..., CurrentUser]:
    def checker(
        user: CurrentUser = Depends(get_current_user),
        container: AppContainer = Depends(get_container),
    ) -> CurrentUser:
        if not user.role.allows(required):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"requires role '{required.value}'",
            )
        if required is Role.ADMIN and container.settings.require_admin_mfa and not user.mfa:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="administrator actions require a session that passed MFA",
            )
        return user

    return checker


require_viewer = require_role(Role.VIEWER)
require_trader = require_role(Role.TRADER)
require_admin = require_role(Role.ADMIN)
