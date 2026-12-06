import httpx
import pytest
import respx

from backend.core.errors import (
    ProviderAuthError,
    ProviderNotFoundError,
    ProviderRateLimitError,
    ProviderRequestError,
    ProviderUnavailableError,
)
from backend.core.resilience import CircuitBreaker, CircuitState
from backend.data.providers.http import ProviderHTTPClient

BASE = "https://api.example.test"
SECRET = "SECRETKEY987654321"


class FakeTime:
    def __init__(self):
        self.t = 0.0
        self.sleeps = []

    def monotonic(self):
        return self.t

    def sleep(self, s):
        self.sleeps.append(s)
        self.t += s


@pytest.fixture
def ft():
    return FakeTime()


def client(ft, **kw):
    return ProviderHTTPClient(
        "test",
        BASE,
        headers={"X-Token": SECRET},
        rate_per_minute=6000,
        sleep=ft.sleep,
        monotonic=ft.monotonic,
        jitter=lambda: 1.0,
        **kw,
    )


@respx.mock
def test_success_sends_header_and_params(ft):
    route = respx.get(f"{BASE}/v1/x").mock(return_value=httpx.Response(200, json={"ok": True}))
    assert client(ft).get_json("/v1/x", {"a": 1}) == {"ok": True}
    request = route.calls.last.request
    assert request.headers["X-Token"] == SECRET
    assert request.url.params["a"] == "1"


@respx.mock
def test_retries_5xx_then_succeeds(ft):
    respx.get(f"{BASE}/x").mock(
        side_effect=[httpx.Response(503), httpx.Response(502), httpx.Response(200, json=[1])]
    )
    assert client(ft).get_json("/x") == [1]
    assert ft.sleeps == [0.5, 1.0]  # exponential backoff (jitter pinned)


@respx.mock
def test_5xx_exhausts_retries(ft):
    respx.get(f"{BASE}/x").mock(return_value=httpx.Response(500))
    with pytest.raises(ProviderUnavailableError, match="HTTP 500"):
        client(ft, max_retries=2).get_json("/x")


@respx.mock
def test_network_errors_retried(ft):
    respx.get(f"{BASE}/x").mock(
        side_effect=[httpx.ConnectError("boom"), httpx.Response(200, json={})]
    )
    assert client(ft).get_json("/x") == {}
    respx.get(f"{BASE}/y").mock(side_effect=httpx.ReadTimeout("slow"))
    with pytest.raises(ProviderUnavailableError, match="ReadTimeout"):
        client(ft, max_retries=1).get_json("/y")


@respx.mock
def test_429_honours_retry_after(ft):
    respx.get(f"{BASE}/x").mock(
        side_effect=[
            httpx.Response(429, headers={"Retry-After": "7"}),
            httpx.Response(200, json={}),
        ]
    )
    assert client(ft).get_json("/x") == {}
    assert sum(ft.sleeps) >= 7


@respx.mock
def test_429_exhausted(ft):
    respx.get(f"{BASE}/x").mock(return_value=httpx.Response(429))
    with pytest.raises(ProviderRateLimitError):
        client(ft, max_retries=1).get_json("/x")


@pytest.mark.parametrize(
    ("status", "exc"),
    [
        (401, ProviderAuthError),
        (403, ProviderAuthError),
        (404, ProviderNotFoundError),
        (422, ProviderRequestError),
    ],
)
@respx.mock
def test_client_errors_not_retried(ft, status, exc):
    route = respx.get(f"{BASE}/x").mock(return_value=httpx.Response(status, text="nope"))
    with pytest.raises(exc):
        client(ft).get_json("/x")
    assert route.call_count == 1


@respx.mock
def test_errors_never_contain_secrets(ft):
    respx.get(f"{BASE}/query").mock(
        return_value=httpx.Response(400, text=f"bad key apikey={SECRET}")
    )
    with pytest.raises(ProviderRequestError) as info:
        client(ft).get_json("/query", {"apikey": SECRET})
    assert SECRET not in str(info.value)
    respx.get(f"{BASE}/down").mock(side_effect=httpx.ConnectError(f"failed for apikey={SECRET}"))
    with pytest.raises(ProviderUnavailableError) as info:
        client(ft, max_retries=0).get_json("/down", {"apikey": SECRET})
    assert SECRET not in str(info.value)


@respx.mock
def test_circuit_breaker_opens(ft):
    respx.get(f"{BASE}/x").mock(return_value=httpx.Response(500))
    breaker = CircuitBreaker(failure_threshold=2, reset_timeout=60, monotonic=ft.monotonic)
    c = client(ft, max_retries=0, breaker=breaker)
    for _ in range(2):
        with pytest.raises(ProviderUnavailableError):
            c.get_json("/x")
    assert breaker.state is CircuitState.OPEN
    with pytest.raises(ProviderUnavailableError, match="circuit open"):
        c.get_json("/x")


@respx.mock
def test_invalid_json(ft):
    respx.get(f"{BASE}/x").mock(return_value=httpx.Response(200, text="<html>"))
    with pytest.raises(Exception, match="invalid JSON"):
        client(ft).get_json("/x")
