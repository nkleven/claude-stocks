"""HTTP client for broker APIs.

Unlike the market-data client, this one separates *safe* requests from order
submission:

* ``get`` / ``delete`` are retried with exponential backoff and jitter on network
  errors, 429 and 5xx (a GET changes nothing; cancelling twice is harmless);
* ``post_once`` sends exactly one request and reports what happened. Whether to
  send again is the caller's decision, made only after looking the order up by
  its client order id (see ``AlpacaBroker.submit_order``).

Error messages carry the request path only, never headers or bodies that could
contain credentials.
"""

from __future__ import annotations

import random
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import httpx

from backend.core.errors import (
    BrokerAuthError,
    BrokerError,
    BrokerRejectedError,
    BrokerUnavailableError,
)
from backend.core.logging import get_logger, redact
from backend.core.resilience import CircuitBreaker, TokenBucket

log = get_logger(__name__)

RETRYABLE_STATUS = {500, 502, 503, 504}


@dataclass(frozen=True)
class PostResult:
    """The outcome of one POST. ``ambiguous`` means the request may or may not have
    been processed (network error after connecting, timeout, 5xx)."""

    status_code: int | None
    body: Any
    ambiguous: bool
    error: str | None = None

    def message(self) -> str:
        if isinstance(self.body, dict) and self.body.get("message"):
            return redact(str(self.body["message"])[:300])
        return redact(str(self.body)[:300]) if self.body else ""


def _json(response: httpx.Response) -> Any:
    if not response.content:
        return None
    try:
        return response.json()
    except ValueError:
        return response.text[:300]


class BrokerHTTPClient:
    def __init__(
        self,
        broker: str,
        base_url: str,
        *,
        headers: dict[str, str] | None = None,
        rate_per_minute: float = 180,
        timeout: float = 30.0,
        max_retries: int = 4,
        backoff_base: float = 0.5,
        backoff_max: float = 20.0,
        breaker: CircuitBreaker | None = None,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
        transport: httpx.BaseTransport | None = None,
        jitter: Callable[[], float] = random.random,
    ):
        self.broker = broker
        self.max_retries = max_retries
        self.backoff_base = backoff_base
        self.backoff_max = backoff_max
        self.breaker = breaker or CircuitBreaker(
            failure_threshold=5, reset_timeout=60, monotonic=monotonic
        )
        self.limiter = TokenBucket(rate_per_minute, monotonic=monotonic, sleep=sleep)
        self.sleep = sleep
        self._jitter = jitter
        self._client = httpx.Client(
            base_url=base_url,
            headers={"User-Agent": "ai-trading-system/0.1", **(headers or {})},
            timeout=httpx.Timeout(timeout, connect=min(10.0, timeout)),
            transport=transport,
            follow_redirects=False,
        )

    def close(self) -> None:
        self._client.close()

    def backoff(self, attempt: int) -> float:
        base = min(self.backoff_max, self.backoff_base * (2**attempt))
        return base * (0.5 + self._jitter() / 2)

    @staticmethod
    def _path(url: str) -> str:
        return urlsplit(url).path or "/"

    def _check_breaker(self, path: str) -> None:
        if not self.breaker.allow():
            raise BrokerUnavailableError(
                self.broker, f"circuit open after repeated failures; not calling {path}"
            )

    def _raise_for(self, response: httpx.Response, path: str) -> None:
        status = response.status_code
        if status in (401, 403):
            raise BrokerAuthError(
                self.broker,
                f"HTTP {status} on {path}: credentials rejected or not permitted",
                status_code=status,
            )
        detail = PostResult(status, _json(response), False).message()
        if 400 <= status < 500:
            raise BrokerRejectedError(
                self.broker, f"HTTP {status} on {path}: {detail}", status_code=status
            )
        raise BrokerError(self.broker, f"unexpected HTTP {status} on {path}", status_code=status)

    def _safe(
        self, method: str, url: str, params: dict[str, Any] | None, allow_404: bool
    ) -> httpx.Response | None:
        path = self._path(url)
        self._check_breaker(path)
        attempt = 0
        while True:
            self.limiter.acquire()
            try:
                response = self._client.request(method, url, params=params)
            except httpx.HTTPError as exc:
                if attempt >= self.max_retries:
                    self.breaker.record_failure()
                    raise BrokerUnavailableError(
                        self.broker, f"network error on {method} {path}: {type(exc).__name__}"
                    ) from None
                delay = self.backoff(attempt)
                log.warning(
                    "broker network error; retrying",
                    extra={"broker": self.broker, "path": path, "attempt": attempt + 1},
                )
                self.sleep(delay)
                attempt += 1
                continue
            status = response.status_code
            if status == 429 or status in RETRYABLE_STATUS:
                if attempt >= self.max_retries:
                    if status != 429:
                        self.breaker.record_failure()
                    raise BrokerUnavailableError(
                        self.broker,
                        f"HTTP {status} on {method} {path} after {attempt + 1} attempts",
                        status_code=status,
                    )
                self.sleep(self.backoff(attempt))
                attempt += 1
                continue
            self.breaker.record_success()
            if status == 404 and allow_404:
                return None
            if status >= 300:
                self._raise_for(response, path)
            return response

    def get(self, url: str, params: dict[str, Any] | None = None) -> Any:
        response = self._safe("GET", url, params, allow_404=False)
        assert response is not None
        return _json(response)

    def get_optional(self, url: str, params: dict[str, Any] | None = None) -> Any | None:
        """The JSON body, or None for 404."""
        response = self._safe("GET", url, params, allow_404=True)
        return None if response is None else _json(response)

    def delete(self, url: str) -> None:
        self._safe("DELETE", url, None, allow_404=False)

    def post_once(self, url: str, body: dict[str, Any]) -> PostResult:
        """Send one POST. Never retried here."""
        path = self._path(url)
        self._check_breaker(path)
        self.limiter.acquire()
        try:
            response = self._client.post(url, json=body)
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            # The connection was never made: the request cannot have been processed.
            self.breaker.record_failure()
            return PostResult(None, None, False, f"{type(exc).__name__}")
        except httpx.HTTPError as exc:
            self.breaker.record_failure()
            return PostResult(None, None, True, f"{type(exc).__name__}")
        status = response.status_code
        if status in RETRYABLE_STATUS:
            self.breaker.record_failure()
            return PostResult(status, _json(response), True, f"HTTP {status}")
        self.breaker.record_success()
        return PostResult(status, _json(response), False)
