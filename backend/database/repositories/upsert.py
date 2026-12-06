"""Portable idempotent bulk insert (INSERT ... ON CONFLICT) for PostgreSQL and SQLite."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Literal

from sqlalchemy import Table
from sqlalchemy.orm import Session

ConflictPolicy = Literal["ignore", "update"]

# Stay well below PostgreSQL's 65535 and SQLite's 32766 bind-parameter limits.
_MAX_PARAMS = 30_000


def bulk_upsert(
    session: Session,
    table: Table,
    rows: Sequence[dict[str, Any]],
    conflict_columns: Sequence[str],
    *,
    policy: ConflictPolicy = "ignore",
    update_columns: Sequence[str] | None = None,
    returning: str | None = None,
) -> int:
    """Insert rows, skipping (``ignore``) or overwriting (``update``) on key conflict.

    Returns the number of rows inserted (``ignore``) or inserted-or-updated
    (``update``). Rows must already be de-duplicated on ``conflict_columns``.
    """
    if not rows:
        return 0
    dialect = session.get_bind().dialect.name
    if dialect == "postgresql":
        from sqlalchemy.dialects.postgresql import insert
    elif dialect == "sqlite":
        from sqlalchemy.dialects.sqlite import insert
    else:  # pragma: no cover - guarded by configuration
        raise NotImplementedError(f"bulk_upsert does not support dialect {dialect!r}")

    returning_col = table.c[returning or conflict_columns[0]]
    chunk_size = max(1, _MAX_PARAMS // max(1, len(rows[0])))
    affected = 0
    for start in range(0, len(rows), chunk_size):
        chunk = list(rows[start : start + chunk_size])
        stmt = insert(table).values(chunk)
        if policy == "update":
            cols = update_columns or [c for c in chunk[0] if c not in conflict_columns]
            stmt = stmt.on_conflict_do_update(
                index_elements=list(conflict_columns),
                set_={c: stmt.excluded[c] for c in cols},
            )
        else:
            stmt = stmt.on_conflict_do_nothing(index_elements=list(conflict_columns))
        result = session.execute(stmt.returning(returning_col))
        affected += len(result.all())
    return affected
