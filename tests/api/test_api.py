from datetime import UTC, date, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from backend.api.app import create_app
from backend.container import AppContainer
from backend.core.config import DEFAULT_TRADING_CONFIG, load_settings, load_trading_config
from backend.core.enums import DataFeedType, Role
from backend.core.errors import ProviderUnavailableError
from backend.core.jobs import JobManager
from backend.core.security import hash_password
from backend.data.models import Quote
from backend.data.providers.registry import ProviderRegistry
from backend.database.repositories.system import UserRepository
from tests.fixtures import FakeProvider, synthetic_daily_bars

PASSWORDS = {"admin": "Admin-Passw0rd!", "trader": "Trader-Passw0rd!", "viewer": "Viewer-Passw0rd!"}
JWT = "j" * 48
SECRET_KEY = "ALPACASECRET123456"


@pytest.fixture
def provider(clock, calendar):
    p = FakeProvider(clock, calendar)
    p.bars["AAPL"] = synthetic_daily_bars("AAPL", date(2024, 6, 3), date(2024, 7, 10), calendar)
    return p


@pytest.fixture
def container(db, provider, clock, cache):
    settings = load_settings(
        _env_file=None,
        database_url=db.url,
        redis_url=None,
        jwt_secret=JWT,
        alpaca_api_secret_key=SECRET_KEY,
        environment="test",
    )
    c = AppContainer.build(
        settings,
        trading=load_trading_config(DEFAULT_TRADING_CONFIG),
        clock=clock,
        db=db,
        cache=cache,
        registry=ProviderRegistry({"fake": provider}, {}),
        jobs=JobManager(cache, clock, inline=True),
        configure_logs=False,
    )
    with db.session() as s:
        for role in Role:
            UserRepository(s).create(
                role.value, hash_password(PASSWORDS[role.value]), role, clock.now()
            )
    return c


@pytest.fixture
def client(container):
    with TestClient(create_app(container)) as c:
        yield c


def token(client, user):
    r = client.post("/api/v1/auth/token", data={"username": user, "password": PASSWORDS[user]})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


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


def test_account_lockout_after_repeated_failures(client):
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
    assert "password" not in r.text and "hash" not in r.text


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
