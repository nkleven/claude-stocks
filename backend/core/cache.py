"""Cache and distributed locks.

``RedisCache`` is used when ``REDIS_URL`` is set; ``MemoryCache`` otherwise (tests,
single-process development). Redis holds nothing that cannot be rebuilt:

* cache reads/writes degrade to a miss / no-op when Redis is unreachable;
* locks fail *closed*: if Redis is unreachable the lock is not acquired and the
  guarded job does not run, so two workers can never run the same job.
"""

from __future__ import annotations

import json
import threading
import time
import uuid
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

from backend.core.errors import LockNotAcquiredError
from backend.core.logging import get_logger

log = get_logger(__name__)


class Cache(ABC):
    backend: str

    @abstractmethod
    def get(self, key: str) -> str | None: ...

    @abstractmethod
    def set(self, key: str, value: str, ttl_seconds: float | None = None) -> None: ...

    @abstractmethod
    def delete(self, key: str) -> None: ...

    @abstractmethod
    def ping(self) -> bool: ...

    @abstractmethod
    def incr(self, key: str, ttl_seconds: float) -> int | None:
        """Add one to a counter that expires ``ttl_seconds`` after its first
        increment (a fixed window). ``None`` when the cache is unreachable."""

    @abstractmethod
    def ttl(self, key: str) -> float | None:
        """Seconds until ``key`` expires; ``None`` if absent, unreachable or no expiry."""

    @abstractmethod
    def _acquire(self, name: str, token: str, ttl_seconds: float) -> bool: ...

    @abstractmethod
    def _release(self, name: str, token: str) -> None: ...

    @abstractmethod
    def _extend(self, name: str, token: str, ttl_seconds: float) -> bool:
        """Reset the expiry of a lock this token still holds. False if it does not."""

    def get_json(self, key: str) -> Any | None:
        raw = self.get(key)
        if raw is None:
            return None
        try:
            return json.loads(raw)
        except ValueError:
            log.warning("discarding corrupt cache entry", extra={"cache_key": key})
            self.delete(key)
            return None

    def set_json(self, key: str, value: Any, ttl_seconds: float | None = None) -> None:
        self.set(key, json.dumps(value, default=str), ttl_seconds)

    @contextmanager
    def lock(self, name: str, ttl_seconds: float = 300.0) -> Iterator[str]:
        """Non-blocking exclusive lock. Raises LockNotAcquiredError if held elsewhere."""
        token = uuid.uuid4().hex
        if not self._acquire(f"lock:{name}", token, ttl_seconds):
            raise LockNotAcquiredError(f"lock '{name}' is held by another process")
        try:
            yield token
        finally:
            self._release(f"lock:{name}", token)


class MemoryCache(Cache):
    backend = "memory"

    def __init__(self, monotonic: Callable[[], float] = time.monotonic):
        self._data: dict[str, tuple[str, float | None]] = {}
        self._mutex = threading.Lock()
        self._monotonic = monotonic

    def _expired(self, expiry: float | None) -> bool:
        return expiry is not None and self._monotonic() >= expiry

    def get(self, key: str) -> str | None:
        with self._mutex:
            item = self._data.get(key)
            if item is None:
                return None
            value, expiry = item
            if self._expired(expiry):
                del self._data[key]
                return None
            return value

    def set(self, key: str, value: str, ttl_seconds: float | None = None) -> None:
        expiry = self._monotonic() + ttl_seconds if ttl_seconds else None
        with self._mutex:
            self._data[key] = (value, expiry)

    def delete(self, key: str) -> None:
        with self._mutex:
            self._data.pop(key, None)

    def ping(self) -> bool:
        return True

    def incr(self, key: str, ttl_seconds: float) -> int | None:
        with self._mutex:
            item = self._data.get(key)
            if item is None or self._expired(item[1]):
                item = ("0", self._monotonic() + ttl_seconds)
            n = int(item[0]) + 1
            self._data[key] = (str(n), item[1])
            return n

    def ttl(self, key: str) -> float | None:
        with self._mutex:
            item = self._data.get(key)
            if item is None or item[1] is None or self._expired(item[1]):
                return None
            return item[1] - self._monotonic()

    def _acquire(self, name: str, token: str, ttl_seconds: float) -> bool:
        with self._mutex:
            item = self._data.get(name)
            if item is not None and not self._expired(item[1]):
                return False
            self._data[name] = (token, self._monotonic() + ttl_seconds)
            return True

    def _release(self, name: str, token: str) -> None:
        with self._mutex:
            item = self._data.get(name)
            if item is not None and item[0] == token:
                del self._data[name]

    def _extend(self, name: str, token: str, ttl_seconds: float) -> bool:
        with self._mutex:
            item = self._data.get(name)
            if item is None or item[0] != token or self._expired(item[1]):
                return False
            self._data[name] = (token, self._monotonic() + ttl_seconds)
            return True


# Compare-and-delete so a worker never releases a lock that expired and was re-acquired.
_RELEASE_SCRIPT = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('del', KEYS[1])
end
return 0
"""


# Fixed-window counter: the expiry is set by the first increment only.
_INCR_SCRIPT = """
local n = redis.call('incr', KEYS[1])
if n == 1 then
    redis.call('pexpire', KEYS[1], ARGV[1])
end
return n
"""


# Compare-and-extend: only the holder can keep a lock alive.
_EXTEND_SCRIPT = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('pexpire', KEYS[1], ARGV[2])
end
return 0
"""


class RedisCache(Cache):
    backend = "redis"

    def __init__(self, url: str | None = None, client: Any | None = None, prefix: str = "ats:"):
        import redis

        self._redis_errors = (redis.RedisError, OSError)
        self._client = client or redis.Redis.from_url(
            url, decode_responses=True, socket_timeout=2.0, socket_connect_timeout=2.0
        )
        self._prefix = prefix

    def _k(self, key: str) -> str:
        return f"{self._prefix}{key}"

    def get(self, key: str) -> str | None:
        try:
            value = self._client.get(self._k(key))
        except self._redis_errors as exc:
            log.warning("redis get failed; treating as cache miss", extra={"error": str(exc)})
            return None
        if isinstance(value, bytes):
            return value.decode()
        return value

    def set(self, key: str, value: str, ttl_seconds: float | None = None) -> None:
        try:
            if ttl_seconds:
                self._client.set(self._k(key), value, px=max(1, int(ttl_seconds * 1000)))
            else:
                self._client.set(self._k(key), value)
        except self._redis_errors as exc:
            log.warning("redis set failed; value not cached", extra={"error": str(exc)})

    def delete(self, key: str) -> None:
        try:
            self._client.delete(self._k(key))
        except self._redis_errors as exc:
            log.warning("redis delete failed", extra={"error": str(exc)})

    def ping(self) -> bool:
        try:
            return bool(self._client.ping())
        except self._redis_errors:
            return False

    def incr(self, key: str, ttl_seconds: float) -> int | None:
        try:
            ms = max(1, int(ttl_seconds * 1000))
            return int(self._client.eval(_INCR_SCRIPT, 1, self._k(key), ms))
        except self._redis_errors as exc:
            log.warning("redis incr failed", extra={"error": str(exc)})
            return None

    def ttl(self, key: str) -> float | None:
        try:
            ms = int(self._client.pttl(self._k(key)))
        except self._redis_errors:
            return None
        return ms / 1000 if ms > 0 else None

    def _acquire(self, name: str, token: str, ttl_seconds: float) -> bool:
        try:
            return bool(
                self._client.set(self._k(name), token, nx=True, px=max(1, int(ttl_seconds * 1000)))
            )
        except self._redis_errors as exc:
            log.error(
                "redis unavailable; lock not acquired (fail closed)", extra={"error": str(exc)}
            )
            return False

    def _release(self, name: str, token: str) -> None:
        try:
            self._client.eval(_RELEASE_SCRIPT, 1, self._k(name), token)
        except self._redis_errors as exc:
            log.warning("redis lock release failed; lock will expire", extra={"error": str(exc)})

    def _extend(self, name: str, token: str, ttl_seconds: float) -> bool:
        try:
            ms = max(1, int(ttl_seconds * 1000))
            return bool(self._client.eval(_EXTEND_SCRIPT, 1, self._k(name), token, ms))
        except self._redis_errors as exc:
            log.error(
                "redis unavailable; lock not extended (fail closed)", extra={"error": str(exc)}
            )
            return False


def build_cache(redis_url: str | None) -> Cache:
    if redis_url:
        return RedisCache(redis_url)
    log.warning("REDIS_URL not set: using in-process memory cache (single process only)")
    return MemoryCache()
