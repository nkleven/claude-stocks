"""Human-confirmed paper connection activation; never submits or cancels an order."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Literal

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from backend.brokerages.base import Broker, BrokerAccount
from backend.brokerages.simulated import SimulatedBroker
from backend.container import AppContainer
from backend.core.credentials import PlatformCredentials
from backend.core.enums import TradingMode
from backend.core.errors import (
    ConfigurationError,
    LockNotAcquiredError,
    PaperAccountNotFlatError,
    RiskControlStateError,
    TradingSystemError,
)
from backend.core.leader import LeaderLock
from backend.core.logging import redact, register_secrets
from backend.core.provenance import account_fingerprint
from backend.database.models import PaperRun, SetupState
from backend.database.repositories.paper_runs import active_run_id, pending_reset, rollover
from backend.database.repositories.system import AuditRepository
from backend.database.repositories.trading import OrderRepository, TradeRepository
from backend.execution.brokers import stored_or_quoted_prices
from backend.execution.fencing import PaperConnectionFence
from backend.execution.paper_connection import read_flat_paper_account, verified_paper_broker
from backend.execution.reconcile import Reconciler
from backend.execution.service import CYCLE_LOCK, CYCLE_LOCK_TTL
from backend.risk.service import FlatPaperConnection

CONFIRMATION = "CONNECT PAPER ACCOUNT"


class PaperSetupConnection:
    def __init__(self, container: AppContainer):
        self.c = container

    @contextmanager
    def _verified_broker(
        self,
        kind: Literal["alpaca", "simulated"],
        key_id: str,
        secret_key: str,
    ) -> Iterator[tuple[Broker, BrokerAccount]]:
        c = self.c
        if kind == "alpaca":
            with verified_paper_broker(
                c.settings,
                c.clock,
                key_id,
                secret_key,
            ) as verified:
                yield verified
            return
        if kind != "simulated":
            raise ValueError("Choose Alpaca paper or the persistent simulator.")
        if key_id or secret_key:
            raise ValueError("The simulator does not use broker keys.")
        defaults = c.deployment_settings or c.settings
        if defaults.simulated_broker_state_path is None:
            raise ConfigurationError("This host has no shared persistent simulator storage.")
        broker = SimulatedBroker(
            clock=c.clock,
            calendar=c.calendar,
            price_of=stored_or_quoted_prices(c.db, c.trading, c.clock, c.market_data),
            starting_cash=defaults.simulated_broker_starting_cash,
            state_path=defaults.simulated_broker_state_path,
        )
        try:
            yield broker, read_flat_paper_account(broker)
        finally:
            broker.close()

    def connect(
        self,
        kind: Literal["alpaca", "simulated"],
        *,
        key_id: str = "",
        secret_key: str = "",
        expected_credential_version: int,
        expected_setup_version: int,
        expected_runs: dict[str, int],
        actor: str,
        reason: str,
        confirmation: str,
    ) -> dict[str, object]:
        c = self.c
        if c.settings.trading_mode is not TradingMode.PAPER or c.risk.account_mode != "paper":
            raise RiskControlStateError("Connection setup is available only in paper mode.")
        if kind not in ("alpaca", "simulated"):
            raise ValueError("Choose Alpaca paper or the persistent simulator.")
        key_id, secret_key = key_id.strip(), secret_key.strip()
        register_secrets((key_id, secret_key))
        text = redact(reason.strip())
        if confirmation != CONFIRMATION:
            raise ValueError(
                f'Type "{CONFIRMATION}" to archive the previous run and establish '
                "this flat paper account's risk baseline. No orders will be cancelled."
            )
        if actor == "system" or not actor.strip() or len(actor) > 64 or not 3 <= len(text) <= 500:
            raise ValueError("A human administrator and a reason of 3-500 characters are required.")
        if not c.vault.persistent:
            raise ConfigurationError(
                "Persistent credential encryption is not configured on this host."
            )
        lease = LeaderLock(c.cache, name=CYCLE_LOCK, ttl_seconds=CYCLE_LOCK_TTL)
        if not lease.acquire():
            raise LockNotAcquiredError("Another paper operation is running. Try again shortly.")
        fence = PaperConnectionFence(
            c.db,
            c.clock,
            "paper",
            dict(c.credential_versions).get("paper-broker", 0),
        )

        def guard_lease() -> None:
            if not lease.renew():
                raise LockNotAcquiredError(
                    "Connection activation lost its lock; nothing was activated."
                )

        def guard() -> None:
            guard_lease()
            fence.require_current()

        try:
            lease.start_heartbeat()
            guard()
            if c.risk.controls().kill_switch:
                raise RiskControlStateError("Connecting an account cannot bypass the kill switch.")
            with c.db.session() as s:
                if pending_reset(s) is not None:
                    raise RiskControlStateError(
                        "Finish the pending paper reset before connecting an account."
                    )
            with self._verified_broker(kind, key_id, secret_key) as (broker, account):
                if broker.name != kind:
                    raise RiskControlStateError(
                        "The paper broker does not match the selected connection."
                    )
                fingerprint = account_fingerprint(broker.name, account.account_id)
                self._settle_previous(broker, fingerprint, actor, guard)
                account = read_flat_paper_account(broker)
                if account_fingerprint(broker.name, account.account_id) != fingerprint:
                    raise RiskControlStateError(
                        "The paper account changed during validation. Try again."
                    )
                guard()
                now = c.clock.now()
                values = (
                    {"broker": "simulated"}
                    if kind == "simulated"
                    else {
                        "broker": "alpaca",
                        "key_id": key_id,
                        "secret_key": secret_key,
                        "account_id": account.account_id,
                    }
                )
                with c.db.session() as s:
                    version = PlatformCredentials(c.db, c.vault, c.clock, "paper").save(
                        "paper-broker",
                        values,
                        expected_version=expected_credential_version,
                        actor=actor,
                        reason=text,
                        session=s,
                    )
                    setup = s.get(SetupState, 1, with_for_update=True)
                    if (setup.version if setup is not None else 0) != expected_setup_version:
                        raise LockNotAcquiredError("Setup changed. Refresh before connecting.")
                    runs = list(
                        s.scalars(
                            select(PaperRun).where(PaperRun.ended_at.is_(None)).with_for_update()
                        )
                    )
                    if {run.broker: run.id for run in runs} != expected_runs:
                        raise LockNotAcquiredError(
                            "The paper run changed. Refresh before connecting."
                        )
                    if pending_reset(s) is not None:
                        raise RiskControlStateError(
                            "Finish the pending paper reset before connecting."
                        )
                    for run in runs:
                        if run.broker != broker.name:
                            run.ended_at = now
                            AuditRepository(s).record(
                                actor,
                                "paper_run.archived",
                                now,
                                "paper_run",
                                run.id,
                                {"reason": text, "broker": run.broker, "connection_change": True},
                            )
                    new = rollover(
                        s,
                        broker=broker.name,
                        expected_run_id=active_run_id(s, "paper", broker.name) or 0,
                        label=f"{kind.capitalize()} paper {now.date().isoformat()}",
                        actor=actor,
                        reason=text,
                        now=now,
                        account_fingerprint=fingerprint,
                    )
                    rec_id = c.risk.start_paper_connection(
                        s,
                        FlatPaperConnection(
                            broker=broker.name,
                            run_id=new.id,
                            credential_version=version,
                            account_fingerprint=fingerprint,
                            equity=account.equity,
                            cash=account.cash,
                            buying_power=max(0.0, account.buying_power),
                            verified_at=now,
                            positions=0,
                            open_orders=0,
                            gross_exposure=account.gross_exposure,
                        ),
                        actor=actor,
                        reason=text,
                    )
                    if setup is None:
                        setup = SetupState(
                            id=1, version=1, progress={}, updated_at=now, updated_by=actor
                        )
                        s.add(setup)
                    else:
                        setup.version += 1
                    setup.progress = {**setup.progress, "broker": False}
                    setup.completed_at, setup.updated_at, setup.updated_by = None, now, actor
                    AuditRepository(s).record(
                        actor,
                        "paper_connection.activated",
                        now,
                        "paper_run",
                        new.id,
                        {
                            "reason": text,
                            "broker": broker.name,
                            "account_fingerprint": fingerprint,
                            "credential_version": version,
                            "setup_version": setup.version,
                            "reconciliation_id": rec_id,
                            "entries_paused_for_setup": True,
                        },
                    )
                    guard_lease()
                    result = {
                        "broker": broker.name,
                        "paper_run_id": new.id,
                        "equity": account.equity,
                        "credential_version": version,
                        "setup_version": setup.version,
                        "reconciliation_id": rec_id,
                    }
                return result
        except (TradingSystemError, ValueError, IntegrityError) as exc:
            error = (
                LockNotAcquiredError("Setup changed concurrently. Refresh before connecting.")
                if isinstance(exc, IntegrityError)
                else exc
            )
            with c.db.session() as s:
                AuditRepository(s).record(
                    actor,
                    "paper_connection.refused",
                    c.clock.now(),
                    "platform_credential",
                    "paper-broker",
                    {"reason": text, "error": redact(str(error)), "broker": kind},
                )
            if error is not exc:
                raise error from None
            raise
        finally:
            lease.release()

    def _settle_previous(
        self,
        new_broker: Broker,
        fingerprint: str,
        actor: str,
        guard: Callable[[], None],
    ) -> None:
        c = self.c
        if c.trader is None or c.broker is None:
            with c.db.session() as s:
                if OrderRepository(s).open("paper") or TradeRepository(s).open("paper"):
                    raise RiskControlStateError(
                        "Reconnect the previous paper account and reconcile its "
                        "unsettled records first."
                    )
            return
        with c.db.session() as s:
            run_id = active_run_id(s, "paper", c.broker.name)
            run = s.get(PaperRun, run_id) if run_id is not None else None
            same_account = (
                c.broker.name == new_broker.name
                and run is not None
                and run.account_fingerprint == fingerprint
            )
        previous_broker = new_broker if same_account else c.broker
        try:
            read_flat_paper_account(previous_broker)
        except PaperAccountNotFlatError as exc:
            # Not the account being connected: closing it here is not on offer.
            raise RiskControlStateError(str(exc)) from None
        rec = Reconciler(
            db=c.db,
            trading=c.trading,
            clock=c.clock,
            broker=previous_broker,
            journal=c.trader.journal,
            risk=c.risk,
            events=c.notifications,
            guard=guard,
        ).run(actor)
        if rec.status != "ok" or rec.positions:
            raise RiskControlStateError(
                "The previous paper account must reconcile cleanly and be flat before switching."
            )
