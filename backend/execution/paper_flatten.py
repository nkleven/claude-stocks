"""Human-approved flattening of a paper account that is about to be connected.

Setup refuses an account that holds positions or working orders. When an administrator
explicitly approves, this module cancels the orders and closes the positions through
the Alpaca *paper* endpoint, then lets the normal connection check run. It never
touches an account that an active paper run is using (the journal would diverge from
the broker; the paper reset flow handles that), never runs while the market is closed,
and approves only the exact state the administrator reviewed.
"""

from __future__ import annotations

import time

from sqlalchemy import select

from backend.brokerages.alpaca import AlpacaBroker
from backend.container import AppContainer
from backend.core.enums import TradingMode
from backend.core.errors import LockNotAcquiredError, RiskControlStateError
from backend.core.leader import LeaderLock
from backend.core.logging import redact, register_secrets
from backend.core.provenance import account_fingerprint
from backend.database.models import PaperRun
from backend.database.repositories.system import AuditRepository
from backend.execution.paper_connection import (
    PaperAccountState,
    inspect_paper_account,
    verified_paper_broker,
)
from backend.execution.service import CYCLE_LOCK, CYCLE_LOCK_TTL

CONFIRMATION = "FLATTEN PAPER ACCOUNT"


class PaperAccountFlattener:
    poll_seconds = 1.0

    def __init__(self, container: AppContainer):
        self.c = container

    def flatten(
        self,
        *,
        key_id: str,
        secret_key: str,
        expected_state_digest: str,
        actor: str,
        reason: str,
        confirmation: str,
    ) -> dict[str, object]:
        c = self.c
        if c.settings.trading_mode is not TradingMode.PAPER or c.risk.account_mode != "paper":
            raise RiskControlStateError("Closing positions is available only in paper mode.")
        key_id, secret_key = key_id.strip(), secret_key.strip()
        register_secrets((key_id, secret_key))
        text = redact(reason.strip())
        if confirmation != CONFIRMATION:
            raise ValueError(
                f'Type "{CONFIRMATION}" to cancel this account\'s open orders, including '
                "protective stops, and close its positions."
            )
        if actor == "system" or not actor.strip() or len(actor) > 64 or not 3 <= len(text) <= 500:
            raise ValueError("A human administrator and a reason of 3-500 characters are required.")
        lease = LeaderLock(c.cache, name=CYCLE_LOCK, ttl_seconds=CYCLE_LOCK_TTL)
        if not lease.acquire():
            raise LockNotAcquiredError("Another paper operation is running. Try again shortly.")
        try:
            lease.start_heartbeat()
            return self._flatten(lease, key_id, secret_key, expected_state_digest, actor, text)
        finally:
            lease.release()

    def _audit(self, actor: str, action: str, fingerprint: str, details: dict[str, object]) -> None:
        with self.c.db.session() as s:
            AuditRepository(s).record(
                actor, action, self.c.clock.now(), "paper_account", fingerprint[:32], details
            )

    def _flatten(
        self,
        lease: LeaderLock,
        key_id: str,
        secret_key: str,
        expected_digest: str,
        actor: str,
        reason: str,
    ) -> dict[str, object]:
        c = self.c
        with verified_paper_broker(c.settings, c.clock, key_id, secret_key, require_flat=False) as (
            broker,
            account,
        ):
            if not isinstance(broker, AlpacaBroker):
                raise RiskControlStateError("Only an Alpaca paper account can be closed here.")
            fingerprint = account_fingerprint(broker.name, account.account_id)
            with c.db.session() as s:
                running = s.scalars(
                    select(PaperRun.id).where(
                        PaperRun.ended_at.is_(None),
                        PaperRun.account_fingerprint == fingerprint,
                    )
                ).first()
            if running is not None:
                raise RiskControlStateError(
                    "This account belongs to the paper run that is currently active. Use "
                    "Reset paper account instead, so the trading journal stays consistent. "
                    "Nothing was closed."
                )
            before = inspect_paper_account(broker, account)
            if before.flat:
                return {"flat": True, "positions_closed": 0, "orders_cancelled": 0}
            if before.digest != expected_digest:
                raise RiskControlStateError(
                    "The account changed after you reviewed it. Connect again to review "
                    "its current positions. Nothing was closed."
                )
            clock = broker.get_clock()
            if before.positions and not clock.is_open:
                opens = clock.next_open.isoformat() if clock.next_open else "the next session"
                raise RiskControlStateError(
                    "Positions can be closed only while the US market is open "
                    f"(next open: {opens}). Nothing was cancelled or closed."
                )
            details: dict[str, object] = {
                "reason": reason,
                "positions": {p.symbol: p.qty for p in before.positions},
                "open_orders": len(before.open_order_ids),
            }
            self._audit(actor, "paper_account.flatten_requested", fingerprint, details)
            if not lease.renew():
                raise LockNotAcquiredError("Closing positions lost its lock; nothing was sent.")
            broker.liquidate_paper_account()
            after = self._await_flat(broker, lease)
            flat = after.flat
            self._audit(
                actor,
                "paper_account.flattened" if flat else "paper_account.flatten_incomplete",
                fingerprint,
                {
                    **details,
                    "remaining_positions": len(after.positions),
                    "remaining_orders": len(after.open_order_ids),
                },
            )
            if not flat:
                raise RiskControlStateError(
                    "Close orders were sent, but the broker has not confirmed a flat account "
                    "yet. Wait a minute, then connect again."
                )
            return {
                "flat": True,
                "positions_closed": len(before.positions),
                "orders_cancelled": len(before.open_order_ids),
            }

    def _await_flat(self, broker: AlpacaBroker, lease: LeaderLock) -> PaperAccountState:
        timeout = self.c.trading.config.execution.cancel_confirm_timeout_seconds * 3
        deadline = time.monotonic() + timeout
        while True:
            state = inspect_paper_account(broker, broker.get_account())
            if state.flat or time.monotonic() >= deadline:
                return state
            if not lease.renew():
                raise LockNotAcquiredError("Closing positions lost its lock mid-way. Retry.")
            time.sleep(self.poll_seconds)
