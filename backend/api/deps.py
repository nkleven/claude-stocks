"""FastAPI dependencies: container access, authentication and role checks."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import OAuth2PasswordBearer

from backend.container import AppContainer
from backend.core.enums import Role
from backend.core.errors import AuthenticationError
from backend.core.security import decode_access_token
from backend.database.repositories.system import UserRepository

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/api/v1/auth/token")


@dataclass(frozen=True)
class CurrentUser:
    username: str
    role: Role
    mfa: bool = False  # this session passed a second factor


def get_container(request: Request) -> AppContainer:
    return request.app.state.container


def get_current_user(
    token: str = Depends(oauth2_scheme),
    container: AppContainer = Depends(get_container),
) -> CurrentUser:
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
    # The user must still exist and be active; role comes from the database, not the
    # token, so demotions and deactivations take effect immediately.
    with container.db.session() as s:
        user = UserRepository(s).get(claims.subject)
        if user is None or not user.is_active or claims.version != user.token_version:
            raise unauthorized  # revoked: logout everywhere, password change, MFA reset
        return CurrentUser(user.username, Role(user.role), claims.mfa)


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
