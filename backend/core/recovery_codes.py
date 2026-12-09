"""Random 96-bit MFA recovery codes, stored only as user-bound hashes."""

import hashlib
import re
import secrets
from datetime import datetime

from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import Session

from backend.database.models import MfaRecoveryCode


def _digest(user_id: int, code: str) -> str | None:
    normalized = code.strip().lower().replace("-", "")
    if re.fullmatch(r"[a-f0-9]{24}", normalized) is None:
        return None
    return hashlib.sha256(f"mfa-recovery:v1:{user_id}:{normalized}".encode()).hexdigest()


def discard(session: Session, user_id: int) -> None:
    session.execute(delete(MfaRecoveryCode).where(MfaRecoveryCode.user_id == user_id))


def rotate(session: Session, user_id: int, now: datetime) -> list[str]:
    discard(session, user_id)
    codes = []
    for _ in range(10):
        raw = secrets.token_hex(12)
        code = "-".join(raw[i : i + 4] for i in range(0, len(raw), 4))
        digest = _digest(user_id, code)
        assert digest is not None
        session.add(MfaRecoveryCode(user_id=user_id, digest=digest, created_at=now))
        codes.append(code)
    session.flush()
    return codes


def consume(session: Session, user_id: int, code: str, now: datetime) -> bool:
    digest = _digest(user_id, code)
    if digest is None:
        return False
    result = session.execute(
        update(MfaRecoveryCode)
        .where(
            MfaRecoveryCode.user_id == user_id,
            MfaRecoveryCode.digest == digest,
            MfaRecoveryCode.used_at.is_(None),
        )
        .values(used_at=now)
    )
    return result.rowcount == 1


def remaining(session: Session, user_id: int) -> int:
    return (
        session.scalar(
            select(func.count())
            .select_from(MfaRecoveryCode)
            .where(MfaRecoveryCode.user_id == user_id, MfaRecoveryCode.used_at.is_(None))
        )
        or 0
    )
