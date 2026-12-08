"""First-run data: the bootstrap administrator."""

from __future__ import annotations

from backend.core.clock import Clock
from backend.core.enums import Role
from backend.core.security import DEFAULT_ADMIN_PASSWORD, DEFAULT_ADMIN_USERNAME, hash_password
from backend.database.repositories.system import AuditRepository, UserRepository
from backend.database.session import Database


def ensure_default_admin(db: Database, clock: Clock) -> bool:
    """Create ``admin`` with the documented default password when the database has
    no users at all. The account must change its password at first login. Returns
    whether it was created; an existing user base is never touched."""
    with db.session() as s:
        users = UserRepository(s)
        if users.count() > 0:
            return False
        now = clock.now()
        user = users.create(
            DEFAULT_ADMIN_USERNAME, hash_password(DEFAULT_ADMIN_PASSWORD), Role.ADMIN, now
        )
        user.must_change_password = True
        AuditRepository(s).record(
            "system",
            "user.bootstrap_admin_created",
            now,
            "user",
            DEFAULT_ADMIN_USERNAME,
            {"role": Role.ADMIN.value, "must_change_password": True},
        )
    return True
