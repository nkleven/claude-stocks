"""Login throttling: fixed-window counters in the shared cache.

* every login attempt counts against the client IP (``LOGIN_ATTEMPTS_PER_IP``);
* every failed attempt counts against the username (``LOGIN_FAILURES_PER_USER``),
  reset by a successful login.

Over either limit the API answers 429 with ``Retry-After`` before it looks at the
password, so a throttled client learns nothing about it. This sits in front of
the permanent account lock (10 consecutive failures, cleared by an admin).

If the cache is unreachable the throttle lets requests through (logged): login
must keep working when Redis is down, and the account lock still applies.
"""

from __future__ import annotations

import hashlib
import math

from fastapi import HTTPException, Request

from backend.core.cache import Cache
from backend.core.config import Settings
from backend.core.logging import get_logger

log = get_logger(__name__)


class ApiThrottle:
    """Shared limits, with stricter process-wide budgets during cache outages."""

    def __init__(self, cache: Cache, settings: Settings):
        self.cache, self.settings = cache, settings

    def _check(self, request: Request, category: str, identity: str, limit: int) -> None:
        key = f"api:{category}:{hashlib.sha256(identity.encode()).hexdigest()}"
        count = self.cache.incr(key, self.settings.api_rate_window_seconds)
        counters = self.cache
        if count is None:
            # Four aggregate keys bound memory and prevent rotating identities
            # from evading the degraded per-process budget.
            log.warning("Shared API throttle unavailable; stricter local budgets active")
            counters = request.app.state.api_fallback
            key = f"api-degraded:{category}"
            count = counters.incr(key, self.settings.api_rate_window_seconds)
            request.state.api_rate_degraded = True
            assert count is not None
        if count > limit:
            wait = counters.ttl(key)
            raise HTTPException(
                429,
                "Too many requests. Wait a moment and try again.",
                headers={
                    "Retry-After": str(
                        max(
                            1,
                            math.ceil(
                                wait if wait is not None else self.settings.api_rate_window_seconds
                            ),
                        )
                    )
                },
            )

    def ip(self, request: Request, principal: str | None = None) -> None:
        """Count a request before routing.

        A request carrying a validly signed, unexpired token counts against its
        principal instead of the client address: browser traffic arrives through the
        dashboard's proxy (and often the host's port mapping), so every operator can
        share one address and would otherwise share one bucket. Unsigned traffic,
        including sign-in attempts, still counts per address.
        """
        emergency = request.url.path == "/api/v1/risk/kill-switch/activate"
        if principal is not None:
            category, identity = "principal", principal
        else:
            category, identity = "ip", request.client.host if request.client else "unknown"
        self._check(
            request,
            f"emergency-{category}" if emergency else category,
            identity,
            self.settings.api_requests_per_ip,
        )

    def user(self, request: Request, username: str) -> None:
        if getattr(request.state, "api_user_counted", False):
            return
        emergency = request.url.path == "/api/v1/risk/kill-switch/activate"
        self._check(
            request,
            "emergency-user" if emergency else "user",
            username,
            self.settings.api_requests_per_user,
        )
        request.state.api_user_counted = True


def _user_key(username: str) -> str:
    digest = hashlib.sha256(username.strip().lower().encode()).hexdigest()[:32]
    return f"login:user:{digest}"


class LoginThrottle:
    def __init__(self, cache: Cache, *, per_ip: int, per_user: int, window_seconds: int):
        self.cache = cache
        self.per_ip = per_ip
        self.per_user = per_user
        self.window = window_seconds

    def _retry_after(self, key: str) -> int:
        ttl = self.cache.ttl(key)
        return max(1, math.ceil(ttl)) if ttl else self.window

    def check(self, ip: str, username: str) -> int | None:
        """Count this attempt. Returns seconds to wait if it must be refused."""
        ip_key = f"login:ip:{ip}"
        n = self.cache.incr(ip_key, self.window)
        if n is None:
            log.warning("login throttle unavailable (cache down); allowing the attempt")
            return None
        if n > self.per_ip:
            log.warning("login throttled by client address", extra={"client": ip, "attempts": n})
            return self._retry_after(ip_key)
        user_key = _user_key(username)
        failures = self.cache.get(user_key)
        if failures is not None and int(failures) >= self.per_user:
            log.warning("login throttled by username", extra={"client": ip})
            return self._retry_after(user_key)
        return None

    def failed(self, username: str) -> None:
        self.cache.incr(_user_key(username), self.window)

    def succeeded(self, username: str) -> None:
        self.cache.delete(_user_key(username))
