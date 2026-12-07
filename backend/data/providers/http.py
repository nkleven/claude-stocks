"""Shared HTTP client for data providers.

Behaviour:
* token-bucket rate limiting per provider;
* retries with exponential backoff + jitter on network errors, 429 and 5xx;
* honours ``Retry-After`` on 429 (pausing all callers of this provider);
* no retry on 4xx errors other than 429;
* a circuit breaker that refuses calls after repeated failures;
* error messages contain only the request *path*, never query strings or headers,
  so API keys cannot leak through exceptions.
"""

from __future__ import annotations

import random
import time
from collections.abc import Callable
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import urlsplit

import httpx

from backend.core.errors import (
    ProviderAuthError,
    ProviderError,
    ProviderNotFoundError,
    ProviderRateLimitError,
    ProviderRequestError,
    ProviderUnavailableError,
)
from backend.core.logging import get_logger, redact
from backend.core.resilience import CircuitBreaker, TokenBucket

log = get_logger(__name__)

RETRYABLE_STATUS = {500, 502, 503, 504}


def _parse_retry_after(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(value)
        return max(0.0, (when - datetime.now(UTC)).total_seconds())
    except (TypeError, ValueError):
        return None


class ProviderHTTPClient:
    def __init__(
        self,
        provider: str,
        base_url: str,
        *,
        headers: dict[str, str] | None = None,
        rate_per_minute: float = 60,
        timeout: float = 30.0,
        max_retries: int = 4,
        backoff_base: float = 0.5,
        backoff_max: float = 30.0,
        breaker: CircuitBreaker | None = None,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
        transport: httpx.BaseTransport | None = None,
        jitter: Callable[[], float] = random.random,
    ):
        self.provider = provider
        self.max_retries = max_retries
        self.backoff_base = backoff_base
        self.backoff_max = backoff_max
        self.breaker = breaker or CircuitBreaker(
            failure_threshold=5, reset_timeout=60, monotonic=monotonic
        )
        self.limiter = TokenBucket(rate_per_minute, monotonic=monotonic, sleep=sleep)
        self._sleep = sleep
        self._jitter = jitter
        self.request_count = 0
        self._client = httpx.Client(
            base_url=base_url,
            headers={"User-Agent": "ai-trading-system/0.1", **(headers or {})},
            timeout=httpx.Timeout(timeout, connect=min(10.0, timeout)),
            transport=transport,
            follow_redirects=False,
        )

    def close(self) -> None:
        self._client.close()

    def _backoff(self, attempt: int) -> float:
        base = min(self.backoff_max, self.backoff_base * (2**attempt))
        return base * (0.5 + self._jitter() / 2)

    @staticmethod
    def _safe_path(url: str) -> str:
        return urlsplit(url).path or "/"

    def get_json(self, url: str, params: dict[str, Any] | None = None) -> Any:
        response = self._get(url, params)
        try:
            return response.json()
        except ValueError:
            raise ProviderError(
                self.provider, f"invalid JSON from {self._safe_path(url)}"
            ) from None

    def get_text(self, url: str, *, max_bytes: int) -> tuple[str, bool]:
        """The body decoded as text, cut at ``max_bytes``; and whether it was cut."""
        body = self._get(url, None).content
        truncated = len(body) > max_bytes
        return body[:max_bytes].decode("utf-8", errors="replace"), truncated

    def _get(self, url: str, params: dict[str, Any] | None) -> httpx.Response:
        path = self._safe_path(url)
        if not self.breaker.allow():
            raise ProviderUnavailableError(
                self.provider, f"circuit open after repeated failures; not calling {path}"
            )
        attempt = 0
        while True:
            self.limiter.acquire()
            self.request_count += 1
            try:
                response = self._client.get(url, params=params)
            except httpx.HTTPError as exc:
                if attempt >= self.max_retries:
                    self.breaker.record_failure()
                    raise ProviderUnavailableError(
                        self.provider, f"network error on {path}: {type(exc).__name__}"
                    ) from None
                delay = self._backoff(attempt)
                log.warning(
                    "provider network error; retrying",
                    extra={
                        "provider": self.provider,
                        "path": path,
                        "attempt": attempt + 1,
                        "delay_s": round(delay, 2),
                        "error": redact(type(exc).__name__),
                    },
                )
                self._sleep(delay)
                attempt += 1
                continue

            status = response.status_code
            if status == 429:
                delay = _parse_retry_after(response.headers.get("Retry-After")) or self._backoff(
                    attempt
                )
                if attempt >= self.max_retries:
                    raise ProviderRateLimitError(
                        self.provider,
                        f"rate limited on {path} after {attempt + 1} attempts",
                        status_code=status,
                    )
                log.warning(
                    "provider rate limited; backing off",
                    extra={"provider": self.provider, "path": path, "delay_s": round(delay, 2)},
                )
                self.limiter.pause_for(delay)
                attempt += 1
                continue
            if status in RETRYABLE_STATUS:
                if attempt >= self.max_retries:
                    self.breaker.record_failure()
                    raise ProviderUnavailableError(
                        self.provider,
                        f"HTTP {status} on {path} after {attempt + 1} attempts",
                        status_code=status,
                    )
                self._sleep(self._backoff(attempt))
                attempt += 1
                continue

            # The provider answered: it is reachable, whatever the status.
            self.breaker.record_success()
            if status in (401, 403):
                raise ProviderAuthError(
                    self.provider,
                    f"HTTP {status} on {path}: credentials rejected or plan does not include "
                    "this endpoint",
                    status_code=status,
                )
            if status == 404:
                raise ProviderNotFoundError(
                    self.provider, f"HTTP 404 on {path}", status_code=status
                )
            if 400 <= status < 500:
                detail = redact(response.text[:300])
                raise ProviderRequestError(
                    self.provider, f"HTTP {status} on {path}: {detail}", status_code=status
                )
            if status >= 300:
                raise ProviderError(
                    self.provider, f"unexpected HTTP {status} on {path}", status_code=status
                )
            return response
