from datetime import UTC, datetime, timedelta

from backend.api.schemas import UserOut
from backend.core.enums import DataFeedType
from backend.core.errors import ProviderUnavailableError
from backend.data.models import Quote
from backend.database.repositories.system import UserRepository
from tests.api.conftest import JWT, PASSWORDS, SECRET_KEY, token


def test_health_and_ready(client):
    assert client.get("/health").json() == {"status": "ok"}
    r = client.get("/ready")
    assert r.status_code == 200 and r.json()["database"] == "ok"
    assert r.headers["X-Content-Type-Options"] == "nosniff"


def test_auth_required(client):
    assert client.get("/api/v1/system/status").status_code == 401
    assert (
        client.get("/api/v1/system/status", headers={"Authorization": "Bearer junk"}).status_code
        == 401
    )


def test_login_and_me(client):
    headers = token(client, "viewer")
    me = client.get("/api/v1/auth/me", headers=headers).json()
    assert me["username"] == "viewer" and me["role"] == "viewer"
    bad = client.post(
        "/api/v1/auth/token", data={"username": "viewer", "password": "wrong-password-1A"}
    )
    assert bad.status_code == 401
    unknown = client.post("/api/v1/auth/token", data={"username": "nobody", "password": "x" * 12})
    assert unknown.status_code == 401 and unknown.json() == bad.json()  # no user enumeration


def test_account_lockout_after_repeated_failures(client, container):
    # Throttling would refuse these attempts first; lift it to reach the lock.
    container.settings = container.settings.model_copy(update={"login_failures_per_user": 100})
    for _ in range(10):
        client.post(
            "/api/v1/auth/token", data={"username": "viewer", "password": "wrong-password-1A"}
        )
    locked = client.post(
        "/api/v1/auth/token", data={"username": "viewer", "password": PASSWORDS["viewer"]}
    )
    assert locked.status_code == 401
    admin = token(client, "admin")
    assert client.post("/api/v1/users/viewer/unlock", headers=admin).status_code == 200
    token(client, "viewer")


def test_login_throttled_per_username_and_per_address(client, container, cache):
    bad = {"username": "viewer", "password": "wrong-password-1A"}
    for _ in range(5):
        assert client.post("/api/v1/auth/token", data=bad).status_code == 401
    # Over the limit: refused before the password is checked, even the right one.
    r = client.post(
        "/api/v1/auth/token", data={"username": "viewer", "password": PASSWORDS["viewer"]}
    )
    assert r.status_code == 429 and 1 <= int(r.headers["Retry-After"]) <= 900
    token(client, "trader")  # other users are unaffected
    # A success resets the per-user count.
    cache.delete(next(k for k in cache._data if k.startswith("login:user:")))
    token(client, "viewer")
    client.post("/api/v1/auth/token", data=bad)
    token(client, "viewer")
    with container.db.session() as s:
        assert UserRepository(s).get("viewer").failed_login_count == 0

    container.settings = container.settings.model_copy(update={"login_attempts_per_ip": 3})
    cache.delete("login:ip:testclient")
    for _ in range(3):
        client.post("/api/v1/auth/token", data={"username": "nobody", "password": "x" * 12})
    r = client.post(
        "/api/v1/auth/token", data={"username": "admin", "password": PASSWORDS["admin"]}
    )
    assert r.status_code == 429


def test_login_throttle_fails_open_when_the_cache_is_down(client, container, monkeypatch):
    monkeypatch.setattr(container.cache, "incr", lambda key, ttl: None)
    for _ in range(30):
        client.post("/api/v1/auth/token", data={"username": "nobody", "password": "x" * 12})
    token(client, "viewer")


def test_deactivated_user_token_rejected(client, container):
    headers = token(client, "viewer")
    with container.db.session() as s:
        UserRepository(s).get("viewer").is_active = False
    assert client.get("/api/v1/auth/me", headers=headers).status_code == 401


def test_rbac(client):
    viewer, trader, admin = (token(client, u) for u in ("viewer", "trader", "admin"))
    assert client.get("/api/v1/audit", headers=viewer).status_code == 403
    assert client.get("/api/v1/audit", headers=admin).status_code == 200
    assert (
        client.post(
            "/api/v1/ingestion/bars", json={"symbols": ["AAPL"]}, headers=viewer
        ).status_code
        == 403
    )
    assert client.get("/api/v1/users", headers=trader).status_code == 403
    r = client.post(
        "/api/v1/users",
        headers=admin,
        json={"username": "newbie", "password": "weakpassword", "role": "viewer"},
    )
    assert r.status_code == 422
    r = client.post(
        "/api/v1/users",
        headers=admin,
        json={"username": "newbie", "password": "Str0ng-Passw0rd!", "role": "trader"},
    )
    assert r.status_code == 201 and r.json()["role"] == "trader"
    assert "Str0ng-Passw0rd!" not in r.text and "hash" not in r.text and "argon2" not in r.text
    assert set(r.json()) <= set(UserOut.model_fields)


def test_system_status_shows_paper_mode_and_no_secrets(client):
    r = client.get("/api/v1/system/status", headers=token(client, "viewer"))
    body = r.json()
    assert body["trading_mode"] == "paper" and body["live_trading_enabled"] is False
    assert len(body["trading_config"]["sha256"]) == 64
    assert body["routing"]["bars"] == "fake"
    assert SECRET_KEY not in r.text and JWT not in r.text
    cfg = client.get("/api/v1/system/config", headers=token(client, "viewer"))
    assert cfg.json()["config"]["risk"]["max_risk_per_trade_pct"] == 0.005
    assert SECRET_KEY not in cfg.text


def test_market_clock_and_calendar(client):
    headers = token(client, "viewer")
    clock = client.get("/api/v1/market/clock", headers=headers).json()
    assert clock["is_open"] is False and clock["next_open"].startswith("2024-07-11T13:30")
    cal = client.get(
        "/api/v1/market/calendar",
        params={"start": "2024-07-01", "end": "2024-07-05"},
        headers=headers,
    ).json()
    assert [s["date"] for s in cal["sessions"]] == [
        "2024-07-01",
        "2024-07-02",
        "2024-07-03",
        "2024-07-05",
    ]
    assert cal["sessions"][2]["early_close"] is True
    assert cal["holidays"] == {"2024-07-04": "Independence Day"}


def test_ingest_then_read_bars(client, container):
    trader = token(client, "trader")
    r = client.post(
        "/api/v1/ingestion/bars",
        headers=trader,
        json={"symbols": ["AAPL"], "start": "2024-06-03T04:00:00Z"},
    )
    assert r.status_code == 202
    job = client.get(f"/api/v1/ingestion/jobs/{r.json()['job_id']}", headers=trader).json()
    assert job["status"] == "finished" and job["result"]["status"] == "succeeded"
    run = client.get(f"/api/v1/ingestion/runs/{job['run_id']}", headers=trader).json()
    assert run["rows_inserted"] == 26 and run["triggered_by"] == "trader"

    viewer = token(client, "viewer")
    bars = client.get("/api/v1/market-data/bars/aapl", headers=viewer, params={"limit": 5}).json()
    assert bars["count"] == 5 and bars["symbol"] == "AAPL"
    assert bars["bars"][-1]["ts"].startswith("2024-07-10")
    assert {"provider", "feed_type", "available_at"} <= set(bars["bars"][0])
    # Point-in-time read: during the 07-10 session only bars through 07-09 are visible.
    pit = client.get(
        "/api/v1/market-data/bars/AAPL",
        headers=viewer,
        params={"as_of": "2024-07-10T15:00:00Z", "limit": 1},
    ).json()
    assert pit["bars"][-1]["ts"].startswith("2024-07-09")
    fresh = client.get("/api/v1/data-quality/freshness/AAPL", headers=viewer).json()
    assert fresh["is_stale"] is False
    gaps = client.get(
        "/api/v1/data-quality/gaps/AAPL",
        headers=viewer,
        params={"start": "2024-06-03", "end": "2024-07-10"},
    ).json()
    assert gaps["missing"] == [] and gaps["stored"] == 26  # Juneteenth excluded
    audit = client.get(
        "/api/v1/audit", headers=token(client, "admin"), params={"action": "ingestion.requested"}
    )
    assert audit.json()[0]["actor"] == "trader"


def test_bars_validation_errors(client):
    viewer = token(client, "viewer")
    assert client.get("/api/v1/market-data/bars/NOPE", headers=viewer).status_code == 404
    assert client.get("/api/v1/market-data/bars/bad$sym", headers=viewer).status_code == 422
    r = client.get(
        "/api/v1/market-data/bars/AAPL", headers=viewer, params={"start": "2024-01-01T00:00:00"}
    )
    assert r.status_code == 422


def test_quote_endpoint(client, provider, clock):
    provider.quotes["AAPL"] = Quote(
        symbol="AAPL",
        ts=clock.now() - timedelta(seconds=3),
        provider="fake",
        feed_type=DataFeedType.REALTIME,
        received_at=clock.now(),
        bid=10.0,
        ask=10.01,
    )
    viewer = token(client, "viewer")
    q = client.get("/api/v1/market-data/quotes/AAPL", headers=viewer).json()
    assert (
        q["usable"] and not q["is_stale"] and q["feed_type"] == "realtime" and not q["from_cache"]
    )
    again = client.get("/api/v1/market-data/quotes/AAPL", headers=viewer).json()
    assert again["from_cache"]
    provider.quotes["MSFT"] = Quote(
        symbol="MSFT",
        ts=clock.now() - timedelta(minutes=10),
        provider="fake",
        feed_type=DataFeedType.DELAYED,
        received_at=clock.now(),
        bid=10.0,
        ask=9.0,
    )
    bad = client.get("/api/v1/market-data/quotes/MSFT", headers=viewer).json()
    assert not bad["usable"] and bad["is_stale"]
    assert {i["code"] for i in bad["issues"]} == {"crossed_quote", "stale_quote"}


def test_provider_errors_map_to_502(client, provider):
    provider.errors["AAPL"] = ProviderUnavailableError("fake", "HTTP 503 after 5 attempts")
    r = client.get("/api/v1/market-data/quotes/AAPL", headers=token(client, "viewer"))
    assert r.status_code == 502 and "503" in r.json()["detail"]


def test_unknown_provider_rejected_before_queueing(client):
    r = client.post(
        "/api/v1/ingestion/bars",
        headers=token(client, "trader"),
        json={"symbols": ["AAPL"], "provider": "polygon"},
    )
    assert r.status_code == 400 and "not configured" in r.json()["detail"]


def test_ingestion_lock_conflict_reported(client, cache):
    with cache.lock("ingest:bars:fake:1Day:all"):
        r = client.post(
            "/api/v1/ingestion/bars", headers=token(client, "trader"), json={"symbols": ["AAPL"]}
        )
    assert r.json()["status"] == "rejected" and "held" in r.json()["error"]


def test_news_earnings_economic_reads(client):
    viewer = token(client, "viewer")
    assert client.get("/api/v1/news", headers=viewer, params={"symbol": "AAPL"}).json() == []
    assert client.get("/api/v1/earnings/AAPL", headers=viewer).json() == []
    assert client.get("/api/v1/economic/CPI", headers=viewer).json() == []
    assert client.get("/api/v1/instruments", headers=viewer).status_code == 200


def test_expired_token_rejected(client, clock):
    headers = token(client, "viewer")
    clock.advance(timedelta(minutes=61))
    assert client.get("/api/v1/auth/me", headers=headers).status_code == 401
    clock.set(datetime(2024, 7, 10, 22, 0, tzinfo=UTC))
