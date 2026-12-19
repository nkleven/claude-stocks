"""Verify first-run consent against actual state and atomically request paper autopilot."""

from __future__ import annotations

from dataclasses import asdict
from typing import Any

from sqlalchemy import select

from backend.container import AppContainer
from backend.core.credentials import PlatformCredentials
from backend.core.enums import Capability, Role, TradingMode
from backend.core.errors import LockNotAcquiredError, RiskControlStateError
from backend.core.logging import redact
from backend.core.setup import SECTIONS, SetupProgressService
from backend.database.models import AccountSnapshot, PaperRun, PlatformSecret, SetupState
from backend.database.repositories.paper_runs import active_run_id, pending_reset
from backend.database.repositories.system import (
    AuditRepository,
    PasskeyRepository,
    UserRepository,
    has_second_factor,
)
from backend.execution.provider_validation import VERIFIED_CAPABILITIES, provider_context
from backend.settings import PaperSettings


class PaperSetupReview:
    def __init__(self, container: AppContainer, settings: PaperSettings):
        self.c, self.settings = container, settings

    def status(self, actor: str) -> dict[str, Any]:
        c = self.c
        progress = SetupProgressService(c.db, c.clock, c.settings.trading_mode.value).status()
        routing = c.registry.routing_table()
        active_versions = dict(c.credential_versions)
        verified_routing = {}
        if c.vault.persistent:
            credentials = PlatformCredentials(c.db, c.vault, c.clock, "paper")
            for name, capability in VERIFIED_CAPABILITIES.items():
                credential_name = f"provider.{name}"
                if routing.get(capability) != name or credential_name not in active_versions:
                    continue
                entry = credentials.read(credential_name)
                if (
                    entry is not None
                    and active_versions[credential_name] == entry.version
                    and entry.values.get("verified_capability") == capability
                    and entry.values.get("verification_context")
                    == provider_context(name, c.settings)
                ):
                    verified_routing[capability] = name
        with c.db.session() as s:
            user = UserRepository(s).get(actor)
            if user is None:
                raise RiskControlStateError("Your account changed. Sign in again before setup.")
            runs = {
                row.broker: row.id
                for row in s.scalars(select(PaperRun).where(PaperRun.ended_at.is_(None)))
            }
            run_id = runs.get(c.broker.name, 0) if c.broker is not None else 0
            snapshot = (
                s.scalar(
                    select(AccountSnapshot)
                    .where(
                        AccountSnapshot.mode == "paper",
                        AccountSnapshot.paper_run_id == run_id,
                        AccountSnapshot.source == f"broker:{c.broker.name}",
                    )
                    .order_by(AccountSnapshot.ts.desc(), AccountSnapshot.id.desc())
                    .limit(1)
                )
                if run_id and not user.must_change_password
                else None
            )
            return {
                **asdict(progress),
                "mode": c.settings.trading_mode.value,
                "writable": c.settings.trading_mode is TradingMode.PAPER,
                "password_change_required": user.must_change_password,
                # A second factor of either kind: authenticator app or passkey.
                "mfa_enabled": has_second_factor(s, user),
                "totp_enabled": user.mfa_enabled,
                "passkeys": PasskeyRepository(s).count(user.id),
                "mfa_required": c.settings.require_admin_mfa,
                "vault_ready": c.vault.persistent,
                "credential_versions": dict(c.credential_versions),
                "broker": c.broker.name if c.broker is not None else None,
                "connection_saved": dict(c.credential_versions).get("paper-broker", 0) > 0
                and c.broker is not None,
                "simulator_available": (
                    c.deployment_settings or c.settings
                ).simulated_broker_state_path
                is not None,
                "paper_run_id": run_id,
                "equity": snapshot.equity if snapshot is not None else None,
                "active_runs": runs,
                "config_sha256": c.trading.sha256,
                "data_routing": routing,
                "verified_data_routing": verified_routing,
                "providers": c.registry.status(),
                "notifications": c.notifications.status(),
            }

    def start(
        self,
        *,
        expected_version: int,
        expected_config_sha256: str,
        expected_credentials: dict[str, int],
        expected_paper_run_id: int,
        actor: str,
        mfa_verified: bool,
        reason: str,
    ) -> dict[str, Any]:
        c, text = self.c, redact(reason.strip())
        if c.settings.trading_mode is not TradingMode.PAPER or c.risk.account_mode != "paper":
            raise RiskControlStateError("First-run setup is available only in paper mode.")
        if actor == "system" or not actor.strip() or not 3 <= len(text) <= 500:
            raise ValueError("A human administrator and a reason of 3-500 characters are required.")
        if not c.vault.persistent:
            raise RiskControlStateError("This host needs persistent credential encryption first.")
        if c.trader is None or c.broker is None or not c.broker.paper:
            raise RiskControlStateError("Connect a paper account before starting autopilot.")
        if expected_credentials.get("paper-broker", 0) < 1:
            raise RiskControlStateError("Validate and save the paper connection in Setup first.")
        c.registry.get(Capability.BARS)
        if not any(item.enabled for item in c.trading.config.strategies.values()):
            raise RiskControlStateError("Enable at least one paper strategy before starting.")
        with c.trader._operation():
            rec = c.trader._reconcile_account(actor)
            if rec.status != "ok" or rec.account is None or rec.positions:
                raise RiskControlStateError(
                    "The paper account did not reconcile cleanly and flat. Review System Health "
                    "and the broker's paper dashboard, then retry Start autopilot."
                )
            if not rec.account.can_trade or rec.account.equity <= 0:
                raise RiskControlStateError(
                    "The paper account must be active, unblocked and have positive equity. "
                    "Review the broker's paper dashboard before retrying Start autopilot."
                )
            now = c.clock.now()
            with c.db.session() as s:
                credentials = {
                    row.name: row.version
                    for row in s.scalars(
                        select(PlatformSecret).order_by(PlatformSecret.name).with_for_update()
                    )
                }
                if credentials != expected_credentials or credentials != dict(
                    c.credential_versions
                ):
                    raise LockNotAcquiredError("Connections changed. Review Setup before starting.")
                if (
                    self.settings.effective().sha256 != expected_config_sha256
                    or c.trading.sha256 != expected_config_sha256
                ):
                    raise LockNotAcquiredError("Settings changed. Review Setup before starting.")
                user = UserRepository(s).get(actor)
                if (
                    user is None
                    or not user.is_active
                    or user.role != Role.ADMIN.value
                    or user.must_change_password
                ):
                    raise RiskControlStateError(
                        "An active admin must set their own password first."
                    )
                setup = s.get(SetupState, 1, with_for_update=True)
                if setup is None or setup.version != expected_version:
                    raise LockNotAcquiredError("Setup changed. Refresh the review before starting.")
                if setup.completed_at is not None:
                    raise RiskControlStateError("Setup is complete. Use Home to pause or resume.")
                if set(setup.progress) != SECTIONS:
                    raise RiskControlStateError("Finish each setup step before starting autopilot.")
                if any(
                    not isinstance(value, bool)
                    or (key in {"broker", "risk", "strategies"} and value)
                    for key, value in setup.progress.items()
                ):
                    raise RiskControlStateError("Required setup steps cannot be skipped.")
                if (
                    c.settings.require_admin_mfa
                    and (not has_second_factor(s, user) or not mfa_verified)
                ) or (not setup.progress["mfa"] and not has_second_factor(s, user)):
                    raise RiskControlStateError(
                        "Enable MFA and sign in with a second factor first."
                    )
                if not setup.progress["notifications"] and (
                    not c.notifications.config.enabled or not c.notifications.delivery_channels
                ):
                    raise RiskControlStateError(
                        "Configure notifications or explicitly skip external delivery."
                    )
                run_id = active_run_id(s, "paper", c.broker.name)
                run = s.get(PaperRun, run_id, with_for_update=True) if run_id is not None else None
                if (
                    run is None
                    or run.id != expected_paper_run_id
                    or run.account_fingerprint is None
                    or pending_reset(s) is not None
                ):
                    raise LockNotAcquiredError(
                        "The paper run changed or a reset is unfinished. Review Setup."
                    )
                setup.completed_at, setup.updated_at, setup.updated_by = now, now, actor
                setup.version += 1
                AuditRepository(s).record(
                    actor,
                    "setup.completed",
                    now,
                    "setup",
                    1,
                    {
                        "reason": text,
                        "version": setup.version,
                        "config_sha256": expected_config_sha256,
                        "credential_versions": credentials,
                        "paper_run_id": run.id,
                        "reconciliation_id": rec.id,
                        "skipped_steps": [key for key, value in setup.progress.items() if value],
                    },
                )
                c.autopilot.change("running", actor, text, session=s)
                c.trader._guard_connection()
        return c.autopilot.status()
