"""FastAPI application factory."""

from __future__ import annotations

import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from backend import __version__
from backend.api.browser_session import SESSION_COOKIE
from backend.api.routers import (
    ai,
    auth,
    autopilot,
    backtests,
    events,
    ingestion,
    market_data,
    notifications,
    operator,
    orgs,
    paper_runs,
    passkeys,
    regime,
    risk,
    scanner,
    settings,
    setup,
    signals,
    system,
    trading,
)
from backend.api.throttle import ApiThrottle
from backend.container import AppContainer
from backend.core.cache import MemoryCache
from backend.core.config import get_settings
from backend.core.errors import (
    AuthenticationError,
    BrokerError,
    CapabilityNotSupportedError,
    LockNotAcquiredError,
    ProviderError,
    ProviderNotFoundError,
    ProviderRateLimitError,
)
from backend.core.logging import get_logger, redact
from backend.core.security import decode_access_token
from backend.execution.runtime import PaperRuntime
from backend.monitoring import Metrics, init_error_reporting

log = get_logger("backend.api")


def _signed_principal(request: Request, container: AppContainer) -> str | None:
    """The subject of a validly signed, unexpired bearer or session token, if any.

    Only the signature and expiry are checked here (no database access); revocation
    and roles are enforced by the route dependencies as before.
    """
    header = request.headers.get("authorization", "")
    scheme, _, bearer = header.partition(" ")
    token = bearer.strip() if scheme.lower() == "bearer" else ""
    token = token or request.cookies.get(SESSION_COOKIE, "")
    if not token:
        return None
    settings = container.settings
    try:
        claims = decode_access_token(
            token, settings.effective_jwt_secret(), settings.jwt_algorithm, container.clock
        )
    except AuthenticationError:
        return None
    return f"user:{claims.subject}"


def create_app(container: AppContainer | None = None) -> FastAPI:
    """Create the app. Pass a container in tests; otherwise one is built from settings."""

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        owned = container is None
        c = container or AppContainer.build(get_settings())
        app.state.container = c
        app.state.paper_runtime = PaperRuntime(c)
        app.state.metrics = Metrics()
        if owned:
            init_error_reporting(c.settings, "api")
            c.record_startup("api")
        try:
            yield
        finally:
            if owned:
                c.close()

    app = FastAPI(
        title="AI Trading System API",
        version=__version__,
        description=(
            "Market data, analysis and (paper) trading control plane. Paper trading is the "
            "default; live trading is disabled unless explicitly authorized."
        ),
        lifespan=lifespan,
    )
    app.state.api_fallback = MemoryCache()
    app.state.event_slots = events.StreamSlots()
    if container is not None:
        app.state.container = container
        app.state.paper_runtime = PaperRuntime(container)
        app.state.metrics = Metrics()

    origins = container.settings.cors_origins if container else get_settings().cors_origins
    if origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=origins,
            allow_credentials=False,
            allow_methods=["GET", "POST", "PATCH", "DELETE"],
            allow_headers=["Authorization", "Content-Type"],
        )

    @app.middleware("http")
    async def request_context(request: Request, call_next):
        request_id = request.headers.get("X-Request-ID") or uuid.uuid4().hex
        started = time.perf_counter()
        refusal = None
        if request.url.path not in ("/health", "/ready", "/metrics"):
            c = request.app.state.container
            try:
                ApiThrottle(c.cache, c.settings).ip(request, _signed_principal(request, c))
            except HTTPException as exc:
                refusal = JSONResponse(
                    status_code=exc.status_code, content={"detail": exc.detail}, headers=exc.headers
                )
        response = refusal if refusal is not None else await call_next(request)
        elapsed_ms = (time.perf_counter() - started) * 1000
        metrics = getattr(request.app.state, "metrics", None)
        if metrics is not None:
            route = request.scope.get("route")
            metrics.observe(
                request.method,
                getattr(route, "path", "unmatched"),
                response.status_code,
                elapsed_ms / 1000,
            )
        response.headers["X-Request-ID"] = request_id[:64]
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        # SSE frames must not wait in a reverse proxy's compression buffer.
        response.headers["Cache-Control"] = (
            "no-store, no-transform"
            if response.headers.get("content-type", "").startswith("text/event-stream")
            else "no-store"
        )
        if getattr(request.state, "api_rate_degraded", False):
            response.headers["X-RateLimit-Backend"] = "degraded-local"
        if request.url.path not in ("/health", "/ready"):
            log.info(
                "request",
                extra={
                    "request_id": request_id[:64],
                    "method": request.method,
                    "path": request.url.path,
                    "status": response.status_code,
                    "duration_ms": round(elapsed_ms, 1),
                },
            )
        return response

    def _error(code: int, message: str) -> JSONResponse:
        return JSONResponse(status_code=code, content={"detail": redact(message)})

    @app.exception_handler(CapabilityNotSupportedError)
    async def _capability(_: Request, exc: CapabilityNotSupportedError):
        return _error(status.HTTP_400_BAD_REQUEST, str(exc))

    @app.exception_handler(LockNotAcquiredError)
    async def _locked(_: Request, exc: LockNotAcquiredError):
        return _error(status.HTTP_409_CONFLICT, str(exc))

    @app.exception_handler(ProviderError)
    async def _provider(_: Request, exc: ProviderError):
        if isinstance(exc, ProviderNotFoundError):
            return _error(status.HTTP_404_NOT_FOUND, str(exc))
        if isinstance(exc, ProviderRateLimitError):
            return _error(status.HTTP_429_TOO_MANY_REQUESTS, str(exc))
        # Everything else, including upstream credential errors (ProviderAuthError), is a
        # bad gateway: our own API must not answer 401/403 for a provider's refusal.
        return _error(status.HTTP_502_BAD_GATEWAY, str(exc))

    @app.exception_handler(BrokerError)
    async def _broker(_: Request, exc: BrokerError):
        # The broker refused or is unreachable (credentials included): a bad gateway,
        # never 401/403 from our own API.
        return _error(status.HTTP_502_BAD_GATEWAY, str(exc))

    @app.exception_handler(Exception)
    async def _unhandled(request: Request, exc: Exception):
        log.exception("unhandled error", extra={"path": request.url.path})
        return _error(status.HTTP_500_INTERNAL_SERVER_ERROR, "internal error")

    app.include_router(system.router)
    app.include_router(auth.router)
    app.include_router(passkeys.router)
    app.include_router(autopilot.router)
    app.include_router(events.router)
    app.include_router(market_data.router)
    app.include_router(ingestion.router)
    app.include_router(signals.router)
    app.include_router(backtests.router)
    app.include_router(risk.router)
    app.include_router(ai.router)
    app.include_router(trading.router)
    app.include_router(notifications.router)
    app.include_router(operator.router)
    app.include_router(regime.router)
    app.include_router(scanner.router)
    app.include_router(settings.router)
    app.include_router(setup.router)
    app.include_router(paper_runs.router)
    app.include_router(orgs.router)
    return app


def app_factory() -> FastAPI:
    """Entry point for ``uvicorn --factory backend.api.app:app_factory``."""
    return create_app()
