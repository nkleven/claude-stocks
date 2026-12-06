"""Sealed approvals: the only thing the order gateway accepts.

An ``ApprovedOrder`` is minted here, and only here, from a ``RiskDecision`` the
engine approved. It carries an HMAC seal over every field, computed with a key
that exists only in this process's memory, so an approval cannot be built by
hand, altered (quantity, symbol, side, prices) or carried to another process.
It also expires after ``risk.approval_ttl_seconds``, so a stale approval cannot
be submitted into a market that has moved. Architecture tests check that no
other module constructs one or calls the sealing function.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta

from backend.core.enums import OrderIntent, OrderSide
from backend.core.errors import RiskViolationError
from backend.risk.models import RiskDecision

_KEY = secrets.token_bytes(32)  # per process; never stored, logged or exported
CLOCK_SKEW = timedelta(seconds=5)


@dataclass(frozen=True)
class ApprovedOrder:
    symbol: str
    side: OrderSide
    intent: OrderIntent
    qty: int
    stop: float | None
    target: float | None
    idempotency_key: str
    decision_id: int | None
    config_sha256: str
    approved_at: datetime
    expires_at: datetime
    seal: str = ""


def _payload(order: ApprovedOrder) -> bytes:
    fields = asdict(replace(order, seal=""))
    return json.dumps(fields, sort_keys=True, default=str).encode()


def _seal(order: ApprovedOrder) -> str:
    return hmac.new(_KEY, _payload(order), hashlib.sha256).hexdigest()


def approve(
    decision: RiskDecision, *, now: datetime, ttl_seconds: int, decision_id: int | None = None
) -> ApprovedOrder:
    """Seal an approved decision. Refuses anything the engine did not approve."""
    if not decision.approved or decision.approved_qty < 1:
        raise RiskViolationError(
            f"risk engine did not approve this order: {'; '.join(decision.reasons) or 'no size'}"
        )
    p = decision.proposal
    order = ApprovedOrder(
        symbol=p.symbol,
        side=p.side,
        intent=p.intent,
        qty=decision.approved_qty,
        stop=p.stop,
        target=p.target,
        idempotency_key=p.idempotency_key,
        decision_id=decision_id,
        config_sha256=decision.config_sha256,
        approved_at=now,
        expires_at=now + timedelta(seconds=ttl_seconds),
    )
    return replace(order, seal=_seal(order))


def verify(order: object, now: datetime) -> ApprovedOrder:
    """Raise ``RiskViolationError`` unless ``order`` is an intact, unexpired approval."""
    if not isinstance(order, ApprovedOrder):
        raise RiskViolationError("only a sealed risk approval can be submitted")
    if not order.seal or not hmac.compare_digest(order.seal, _seal(order)):
        raise RiskViolationError("approval seal is invalid: altered or not issued by this process")
    if now > order.expires_at:
        raise RiskViolationError("approval has expired; evaluate the order again")
    if order.approved_at > now + CLOCK_SKEW:
        raise RiskViolationError("approval is timestamped in the future")
    if order.qty < 1:
        raise RiskViolationError("approval has no quantity")
    return order
