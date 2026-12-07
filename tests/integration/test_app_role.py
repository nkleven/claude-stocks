"""The least-privilege application role: row access only, no schema changes,
no superuser or BYPASSRLS, so row-level security applies to it."""

from __future__ import annotations

import pytest
from sqlalchemy import create_engine, make_url, text
from sqlalchemy.exc import DBAPIError

from backend.database.roles import RoleSetupError, ensure_app_role

ROLE = "ats_app_role_test"
PASSWORD = "app-role-test-password-123"


@pytest.fixture
def pg(db):
    if db.engine.dialect.name != "postgresql":
        pytest.skip("the application role is a PostgreSQL feature")
    return db


def test_validation_refuses_bad_input(pg):
    with pytest.raises(RoleSetupError, match="role name"):
        ensure_app_role(pg.engine, "Bad-Name", PASSWORD)
    with pytest.raises(RoleSetupError, match="at least"):
        ensure_app_role(pg.engine, ROLE, "short")
    owner = make_url(str(pg.engine.url)).username
    with pytest.raises(RoleSetupError, match="differ"):
        ensure_app_role(pg.engine, owner, PASSWORD)


def test_app_role_can_use_rows_but_not_change_the_schema(pg):
    first = ensure_app_role(pg.engine, ROLE, PASSWORD)
    again = ensure_app_role(pg.engine, ROLE, PASSWORD)  # idempotent
    assert again["created"] is False
    assert first["superuser"] is False
    assert first["bypassrls"] is False

    url = pg.engine.url.set(username=ROLE, password=PASSWORD)
    engine = create_engine(url)
    try:
        with engine.begin() as conn:
            conn.execute(text("SELECT set_config('app.platform_admin', 'on', true)"))
            conn.execute(
                text(
                    "INSERT INTO organizations (slug, name, status, plan, "
                    "subscription_status, created_by, created_at) VALUES "
                    "('rolecheck', 'Role check', 'active', 'none', 'none', 'test', now())"
                )
            )
            assert conn.execute(text("SELECT count(*) FROM organizations")).scalar() == 1
            assert conn.execute(text("SELECT count(*) FROM users")).scalar() == 0
        with engine.begin() as conn:
            # Row-level security applies: without a tenant context the row is hidden.
            assert conn.execute(text("SELECT count(*) FROM organizations")).scalar() == 0
        for statement in (
            "CREATE TABLE evil (id int)",
            "DROP TABLE users",
            "ALTER TABLE users ADD COLUMN evil int",
            "UPDATE alembic_version SET version_num = 'x'",
        ):
            with pytest.raises(DBAPIError, match=r"permission denied|must be owner"):
                with engine.begin() as conn:
                    conn.exec_driver_sql(statement)
    finally:
        engine.dispose()
        with pg.engine.begin() as conn:
            conn.exec_driver_sql(f'DROP OWNED BY "{ROLE}"')
            conn.exec_driver_sql(f'DROP ROLE "{ROLE}"')
