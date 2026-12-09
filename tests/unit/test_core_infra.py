"""Logging redaction, rate limiting, circuit breaker, cache/locks, security."""

import json
import logging
from datetime import UTC, datetime, timedelta

import fakeredis
import pytest

from backend.core.cache import MemoryCache, RedisCache
from backend.core.clock import FixedClock
from backend.core.enums import Role
from backend.core.errors import AuthenticationError, LockNotAcquiredError
from backend.core.logging import JsonFormatter, clear_registered_secrets, redact, register_secrets
from backend.core.resilience import CircuitBreaker, CircuitState, TokenBucket
from backend.core.security import (
    create_access_token,
    decode_access_token,
    hash_password,
    validate_password_strength,
    verify_password,
)


class FakeTime:
    def __init__(self):
        self.t = 1000.0
        self.sleeps: list[float] = []

    def monotonic(self):
        return self.t

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.t += seconds


# -- redaction ------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _clean_secrets():
    clear_registered_secrets()
    yield
    clear_registered_secrets()


def test_redact_registered_secret_values():
    register_secrets(["sk_live_ABCDEF123456"])
    assert redact("using key sk_live_ABCDEF123456 now") == "using key *** now"


@pytest.mark.parametrize(
    "text",
    [
        "GET https://www.alphavantage.co/query?function=X&apikey=ABC123SECRET",
        "GET https://api.polygon.io/v2/x?apiKey=ABC123SECRET&limit=1",
        "headers={'Authorization': 'Bearer ABC123SECRET'}",
        "{'APCA-API-SECRET-KEY': 'ABC123SECRET'}",
        "postgresql+psycopg://trading:ABC123SECRET@db:5432/trading",
        "X-Finnhub-Token: ABC123SECRET",
    ],
)
def test_redact_patterns(text):
    assert "ABC123SECRET" not in redact(text)


def test_json_formatter_redacts_message_extras_and_exceptions():
    register_secrets(["TOPSECRETVALUE"])
    formatter = JsonFormatter()
    try:
        raise RuntimeError("failed with TOPSECRETVALUE")
    except RuntimeError:
        import sys

        record = logging.LogRecord(
            "t", logging.ERROR, __file__, 1, "msg %s", ("TOPSECRETVALUE",), sys.exc_info()
        )
    record.url = "https://x?apikey=TOPSECRETVALUE"
    out = formatter.format(record)
    assert "TOPSECRETVALUE" not in out
    payload = json.loads(out)
    assert payload["level"] == "ERROR" and "exception" in payload


# -- token bucket ---------------------------------------------------------------------


def test_token_bucket_limits_rate():
    ft = FakeTime()
    bucket = TokenBucket(60, capacity=2, monotonic=ft.monotonic, sleep=ft.sleep)
    for _ in range(2):
        assert bucket.acquire() == 0
    waited = bucket.acquire()  # third request must wait ~1s at 60/min
    assert waited == pytest.approx(1.0)


def test_token_bucket_pause():
    ft = FakeTime()
    bucket = TokenBucket(600, capacity=5, monotonic=ft.monotonic, sleep=ft.sleep)
    bucket.pause_for(30)
    waited = bucket.acquire()
    assert waited >= 30


def test_token_bucket_rejects_bad_rate():
    with pytest.raises(ValueError):
        TokenBucket(0)


# -- circuit breaker ------------------------------------------------------------------


def test_circuit_breaker_opens_and_recovers():
    ft = FakeTime()
    cb = CircuitBreaker(failure_threshold=3, reset_timeout=60, monotonic=ft.monotonic)
    for _ in range(3):
        assert cb.allow()
        cb.record_failure()
    assert cb.state is CircuitState.OPEN
    assert not cb.allow()
    ft.t += 61
    assert cb.state is CircuitState.HALF_OPEN
    assert cb.allow()  # one trial
    assert not cb.allow()  # only one trial at a time
    cb.record_success()
    assert cb.state is CircuitState.CLOSED and cb.allow()


def test_circuit_breaker_half_open_failure_reopens():
    ft = FakeTime()
    cb = CircuitBreaker(failure_threshold=1, reset_timeout=10, monotonic=ft.monotonic)
    cb.record_failure()
    ft.t += 11
    assert cb.allow()
    cb.record_failure()
    assert cb.state is CircuitState.OPEN


# -- cache and locks ------------------------------------------------------------------


@pytest.fixture(params=["memory", "redis"])
def cache(request):
    if request.param == "memory":
        ft = FakeTime()
        c = MemoryCache(monotonic=ft.monotonic)
        c.fake_time = ft
        return c
    return RedisCache(client=fakeredis.FakeRedis(decode_responses=True))


def test_cache_get_set_delete(cache):
    assert cache.get("k") is None
    cache.set("k", "v")
    assert cache.get("k") == "v"
    cache.set_json("j", {"a": 1})
    assert cache.get_json("j") == {"a": 1}
    cache.delete("k")
    assert cache.get("k") is None
    assert cache.ping()


def test_memory_cache_ttl():
    ft = FakeTime()
    c = MemoryCache(monotonic=ft.monotonic)
    c.set("k", "v", ttl_seconds=5)
    ft.t += 4
    assert c.get("k") == "v"
    ft.t += 2
    assert c.get("k") is None


def test_corrupt_json_entry_discarded(cache):
    cache.set("j", "{not json")
    assert cache.get_json("j") is None
    assert cache.get("j") is None


def test_lock_is_exclusive_and_released(cache):
    with cache.lock("job"):
        with pytest.raises(LockNotAcquiredError):
            with cache.lock("job"):
                pass
    with cache.lock("job"):
        pass


class _BrokenRedis:
    def __getattr__(self, name):
        def fail(*a, **k):
            raise ConnectionError("redis down")

        return fail


def test_redis_unavailable_degrades_cache_but_fails_lock_closed():
    c = RedisCache(client=_BrokenRedis())
    c.set("k", "v")  # no exception
    assert c.get("k") is None
    assert not c.ping()
    with pytest.raises(LockNotAcquiredError):
        with c.lock("job"):
            pass


# -- security -------------------------------------------------------------------------


def test_password_hashing():
    h = hash_password("Correct-Horse-9")
    assert h.startswith("$argon2id$")
    assert verify_password("Correct-Horse-9", h)
    assert not verify_password("wrong-password-9", h)
    assert not verify_password("x", "not-a-hash")


@pytest.mark.parametrize("pw", ["short1A!", "alllowercaseletters", "ALLUPPER12345"])
def test_weak_passwords_rejected(pw):
    with pytest.raises(ValueError):
        validate_password_strength(pw)


def test_jwt_roundtrip_and_expiry():
    clock = FixedClock(datetime(2025, 1, 2, 12, tzinfo=UTC))
    token, claims = create_access_token("alice", Role.TRADER, "s" * 40, 30, clock=clock)
    decoded = decode_access_token(token, "s" * 40, clock=clock)
    assert decoded.subject == "alice" and decoded.role is Role.TRADER
    assert decoded.token_id == claims.token_id
    clock.advance(timedelta(minutes=31))
    with pytest.raises(AuthenticationError, match="expired"):
        decode_access_token(token, "s" * 40, clock=clock)


def test_jwt_wrong_secret_and_tampering():
    token, _ = create_access_token("alice", Role.VIEWER, "a" * 40, 30)
    with pytest.raises(AuthenticationError):
        decode_access_token(token, "b" * 40)
    header, payload, sig = token.split(".")
    with pytest.raises(AuthenticationError):
        decode_access_token(f"{header}.{payload}x.{sig}", "a" * 40)


def test_role_ordering():
    assert Role.ADMIN.allows(Role.TRADER)
    assert Role.TRADER.allows(Role.VIEWER)
    assert not Role.VIEWER.allows(Role.TRADER)


def test_log_calls_never_overwrite_reserved_record_attributes():
    """``extra={"name": ...}`` raises KeyError inside logging, but only when the level
    is enabled, so tests running at WARNING would miss an info call. Checked statically
    for every ``extra=`` dict literal in backend/."""
    import ast
    import logging
    from pathlib import Path

    reserved = set(vars(logging.LogRecord("x", logging.INFO, "f", 1, "m", None, None)))
    reserved |= {"message", "asctime"}
    bad = []
    for path in (Path(__file__).resolve().parents[2] / "backend").rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if not isinstance(node, ast.Call):
                continue
            for kw in node.keywords:
                if kw.arg == "extra" and isinstance(kw.value, ast.Dict):
                    keys = {k.value for k in kw.value.keys if isinstance(k, ast.Constant)}
                    if keys & reserved:
                        bad.append(f"{path.name}:{node.lineno} {sorted(keys & reserved)}")
    assert not bad, bad


def test_saved_connections_register_only_secret_fields_for_redaction():
    from backend.core.credentials import PlatformCredentials
    from backend.core.logging import clear_registered_secrets, redact

    clear_registered_secrets()
    try:
        PlatformCredentials._register(
            {
                "host": "smtp.example.com",
                "port": "2525",
                "security": "starttls",
                "from": "alerts@example.com",
                "to": "ops@example.com",
                "username": "mailer-login",
                "password": "mailer-password-1",
            }
        )
        PlatformCredentials._register(
            {
                "broker": "alpaca",
                "key_id": "PKTESTKEY1",
                "secret_key": "s3cr3t-value",
                "account_id": "PA123456",
            }
        )
        text = redact(
            "sent 2525 shares via smtp.example.com from alerts@example.com to ops@example.com "
            "for PA123456 with mailer-login mailer-password-1 PKTESTKEY1 s3cr3t-value"
        )
        for public in ("2525", "smtp.example.com", "alerts@example.com", "PA123456"):
            assert public in text
        for secret in ("mailer-login", "mailer-password-1", "PKTESTKEY1", "s3cr3t-value"):
            assert secret not in text
    finally:
        clear_registered_secrets()
