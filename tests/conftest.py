"""Shared fixtures.

Database: ``TEST_DATABASE_URL`` (e.g. PostgreSQL) if set, else a temporary SQLite file.
Migrations run once per session through Alembic (so the migration itself is tested);
every test starts with empty tables.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime

import pytest
from sqlalchemy import MetaData

from backend.core.cache import MemoryCache
from backend.core.calendar import TradingCalendar
from backend.core.clock import FixedClock
from backend.core.config import DEFAULT_TRADING_CONFIG, load_trading_config
from backend.database.base import Base
from backend.database.session import Database, run_migrations


@pytest.fixture(scope="session")
def db_url(tmp_path_factory) -> str:
    url = os.environ.get("TEST_DATABASE_URL")
    if url:
        return url
    return f"sqlite:///{tmp_path_factory.mktemp('db') / 'test.db'}"


@pytest.fixture(scope="session")
def migrated_db(db_url):
    db = Database(db_url)
    # Start from an empty schema (previous runs may have left tables behind).
    meta = MetaData()
    meta.reflect(db.engine)
    meta.drop_all(db.engine)
    run_migrations(db_url)
    yield db
    db.dispose()


@pytest.fixture
def db(migrated_db) -> Database:
    tables = [t.name for t in reversed(Base.metadata.sorted_tables)]
    with migrated_db.engine.begin() as conn:
        if conn.dialect.name == "postgresql":
            conn.exec_driver_sql(f"TRUNCATE {', '.join(tables)} RESTART IDENTITY CASCADE")
        else:
            for t in tables:
                conn.exec_driver_sql(f"DELETE FROM {t}")  # noqa: S608 - fixed table names
    return migrated_db


@pytest.fixture
def calendar() -> TradingCalendar:
    return TradingCalendar()


@pytest.fixture
def clock() -> FixedClock:
    # Wednesday 2024-07-10 18:00 ET (after the close).
    return FixedClock(datetime(2024, 7, 10, 22, 0, tzinfo=UTC))


@pytest.fixture
def trading_config():
    return load_trading_config(DEFAULT_TRADING_CONFIG).config


@pytest.fixture
def cache() -> MemoryCache:
    return MemoryCache()
