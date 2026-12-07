"""Least-privilege PostgreSQL role for the running application.

Migrations run as the schema owner. The API and the worker connect as a separate
login role that can read and write rows but cannot change the schema. It is
neither a superuser nor BYPASSRLS, so row-level security applies to it.
"""

from __future__ import annotations

import re

from sqlalchemy import Engine, text

ROLE_NAME = re.compile(r"[a-z_][a-z0-9_]{0,62}")
MIN_PASSWORD_LENGTH = 16


class RoleSetupError(RuntimeError):
    pass


def ensure_app_role(engine: Engine, role: str, password: str) -> dict[str, object]:
    """Create or update ``role`` and grant it row access to the current schema.

    Idempotent. Run it as the schema owner, after migrations. Refuses to modify
    the connecting role itself.
    """
    if engine.dialect.name != "postgresql":
        raise RoleSetupError("an application role is only used with PostgreSQL")
    if not ROLE_NAME.fullmatch(role):
        raise RoleSetupError("role name must be lowercase letters, digits or underscores")
    if len(password) < MIN_PASSWORD_LENGTH:
        raise RoleSetupError(
            f"the application role password must have at least {MIN_PASSWORD_LENGTH} characters"
        )
    with engine.begin() as conn:
        owner = conn.execute(text("SELECT current_user")).scalar_one()
        if owner == role:
            raise RoleSetupError("the application role must differ from the migration role")
        db = conn.execute(text("SELECT current_database()")).scalar_one()
        literal = conn.execute(text("SELECT quote_literal(:p)"), {"p": password}).scalar_one()
        exists = conn.execute(
            text("SELECT 1 FROM pg_roles WHERE rolname = :r"), {"r": role}
        ).first()
        attrs = "LOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOREPLICATION"
        verb = "ALTER" if exists else "CREATE"
        conn.exec_driver_sql(f'{verb} ROLE "{role}" {attrs} PASSWORD {literal}')
        statements = [
            f'GRANT CONNECT ON DATABASE "{db}" TO "{role}"',
            f'GRANT USAGE ON SCHEMA public TO "{role}"',
            f'GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO "{role}"',
            f'GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO "{role}"',
            # Tables created by later migrations (run by this owner) are covered too.
            f'ALTER DEFAULT PRIVILEGES FOR ROLE "{owner}" IN SCHEMA public '
            f'GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO "{role}"',
            f'ALTER DEFAULT PRIVILEGES FOR ROLE "{owner}" IN SCHEMA public '
            f'GRANT USAGE, SELECT ON SEQUENCES TO "{role}"',
            f'REVOKE CREATE ON SCHEMA public FROM "{role}"',
        ]
        has_alembic = conn.execute(text("SELECT to_regclass('public.alembic_version')")).scalar()
        if has_alembic is not None:
            # The schema version is read-only for the application.
            statements.append(f'REVOKE INSERT, UPDATE, DELETE ON alembic_version FROM "{role}"')
        for statement in statements:
            conn.exec_driver_sql(statement)
        row = conn.execute(
            text("SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = :r"), {"r": role}
        ).one()
    return {"role": role, "created": not exists, "superuser": row[0], "bypassrls": row[1]}
