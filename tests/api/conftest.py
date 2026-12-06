"""Shared API test fixtures: a container with an in-memory provider and one user per role."""

from datetime import date

import pytest
from fastapi.testclient import TestClient

from backend.api.app import create_app
from backend.container import AppContainer
from backend.core.config import DEFAULT_TRADING_CONFIG, load_settings, load_trading_config
from backend.core.enums import Role
from backend.core.jobs import JobManager
from backend.core.security import hash_password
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
