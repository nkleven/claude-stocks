"""Shared fixtures.

Database: ``TEST_DATABASE_URL`` (e.g. PostgreSQL) if set, else a temporary SQLite file.
Migrations run once per session through Alembic (so the migration itself is tested);
every test starts with empty tables and an explicit completed synthetic setup.
Setup tests remove that fixture state to exercise a genuinely fresh installation.

Settings: every test starts from a clean environment. Variables that ``Settings``
reads (provider/broker keys, SMTP, trading mode, ...) are removed and the ``.env``
file is ignored, so a developer's shell or a cloud environment cannot leak into
results. Tests that need a value set it themselves with ``monkeypatch.setenv``.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime

import pytest
from sqlalchemy import MetaData

from backend.core import config as config_module
from backend.core.cache import MemoryCache
from backend.core.calendar import TradingCalendar
from backend.core.clock import FixedClock
from backend.core.config import DEFAULT_TRADING_CONFIG, Settings, load_trading_config
from backend.database.base import Base
from backend.database.models import SetupState
from backend.database.session import Database, run_migrations


def _settings_env_names() -> set[str]:
    """Lower-cased environment variable names ``Settings`` reads (derived from the model)."""
    prefix = (Settings.model_config.get("env_prefix") or "").lower()
    names: set[str] = set()
    for name, field in Settings.model_fields.items():
        names.add(prefix + name.lower())
        for alias in (field.alias, field.validation_alias):
            if isinstance(alias, str):
                names.add(alias.lower())
    return names


_SETTINGS_ENV_NAMES = _settings_env_names()


@pytest.fixture(autouse=True)
def _hermetic_settings(monkeypatch):
    # Settings match env names case-insensitively, so compare lower-cased.
    for key in list(os.environ):
        if key.lower() in _SETTINGS_ENV_NAMES:
            monkeypatch.delenv(key, raising=False)
    # Never read the repository's (or cwd's) .env file.
    monkeypatch.setitem(Settings.model_config, "env_file", None)
    config_module.get_settings.cache_clear()
    config_module.get_trading_config.cache_clear()
    yield
    config_module.get_settings.cache_clear()
    config_module.get_trading_config.cache_clear()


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
    if db.engine.dialect.name == "postgresql":
        # Row-level-security policies reference other tables, so drop with CASCADE.
        with db.engine.begin() as conn:
            for table in meta.sorted_tables:
                conn.exec_driver_sql(f'DROP TABLE IF EXISTS "{table.name}" CASCADE')
    else:
        meta.drop_all(db.engine)
    run_migrations(db_url)
    yield db
    db.dispose()


@pytest.fixture
def db(migrated_db, clock) -> Database:
    tables = [t.name for t in reversed(Base.metadata.sorted_tables)]
    with migrated_db.engine.begin() as conn:
        if conn.dialect.name == "postgresql":
            conn.exec_driver_sql(f"TRUNCATE {', '.join(tables)} RESTART IDENTITY CASCADE")
        else:
            for t in tables:
                conn.exec_driver_sql(f"DELETE FROM {t}")  # noqa: S608 - fixed table names
    with migrated_db.session() as s:
        s.add(
            SetupState(
                id=1,
                version=1,
                progress={},
                completed_at=clock.now(),
                updated_at=clock.now(),
                updated_by="synthetic-test-fixture",
            )
        )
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
