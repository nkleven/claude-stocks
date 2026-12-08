"""Host-only browser cookies and session-bound CSRF; bearer clients remain separate."""

import hashlib
import hmac

from fastapi import HTTPException, Request, Response

SESSION_COOKIE = "__Host-ats_session"
CSRF_COOKIE = "__Host-ats_csrf"
CSRF_HEADER = "X-CSRF-Token"
SAFE_METHODS = frozenset(("GET", "HEAD", "OPTIONS"))


def csrf_token(token: str, secret: str) -> str:
    return hmac.new(
        secret.encode(), b"browser-csrf:v1:" + token.encode(), hashlib.sha256
    ).hexdigest()


def set_cookies(response: Response, token: str, secret: str) -> None:
    for name, value, private in (
        (SESSION_COOKIE, token, True),
        (CSRF_COOKIE, csrf_token(token, secret), False),
    ):
        response.set_cookie(name, value, httponly=private, secure=True, samesite="strict", path="/")


def clear_cookies(response: Response) -> None:
    for name in (SESSION_COOKIE, CSRF_COOKIE):
        response.delete_cookie(
            name, httponly=name == SESSION_COOKIE, secure=True, samesite="strict", path="/"
        )


def require_login_origin(request: Request) -> None:
    # Next's same-origin proxy forwards the public host/protocol. Browser form
    # submissions cannot forge these headers without a CORS preflight.
    host = request.headers.get("x-forwarded-host") or request.headers.get("host", "")
    protocol = request.headers.get("x-forwarded-proto") or request.url.scheme
    if (
        protocol not in ("http", "https")
        or request.headers.get("origin") != f"{protocol}://{host}"
        or request.headers.get("sec-fetch-site") == "cross-site"
    ):
        raise HTTPException(403, "Sign in from this application's own page.")


def credential(request: Request, bearer: str | None, secret: str) -> str:
    request.state.cookie_authenticated = False
    if bearer:
        return bearer
    token = request.cookies.get(SESSION_COOKIE)
    if not token:
        raise HTTPException(401, "Not authenticated", headers={"WWW-Authenticate": "Bearer"})
    if request.method not in SAFE_METHODS:
        supplied = request.headers.get(CSRF_HEADER, "")
        if not supplied.isascii() or not hmac.compare_digest(supplied, csrf_token(token, secret)):
            raise HTTPException(403, "Session safety check failed. Reload the page and try again.")
    request.state.cookie_authenticated = True
    return token
