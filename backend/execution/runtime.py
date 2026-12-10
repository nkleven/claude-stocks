"""Atomic paper service-bundle refresh, preserving transports and credential keys."""

from __future__ import annotations

import threading

from backend.container import AppContainer
from backend.core.credentials import PlatformCredentials
from backend.core.enums import TradingMode
from backend.core.logging import get_logger, redact
from backend.database.repositories.system import AuditRepository
from backend.settings import PaperSettings

log = get_logger(__name__)


class PaperRuntime:
    def __init__(self, container: AppContainer):
        self.current = container
        self.base = container.trading
        self.version: int | None = None
        # Why the last refresh could not apply settings or connections, if it failed.
        # The last good bundle keeps serving, so the kill switch, setup and a settings
        # rollback stay reachable and the worker keeps managing protective exits.
        self.failure: str | None = None
        self._lock = threading.Lock()

    @property
    def settings(self) -> PaperSettings:
        c = self.current
        return PaperSettings(c.db, self.base, c.clock, c.settings.trading_mode.value)

    def refresh(self) -> AppContainer:
        if self.current.settings.trading_mode is not TradingMode.PAPER:
            return self.current
        with self._lock:
            try:
                replacement = self._refresh()
            except Exception as exc:  # keep serving the last good bundle
                self._failed(exc)
                return self.current
            if self.failure is not None:
                log.warning("paper runtime refresh recovered")
                self.failure = None
            return replacement

    def _failed(self, exc: Exception) -> None:
        message = redact(f"{type(exc).__name__}: {exc}")[:500]
        if message == self.failure:
            return  # already recorded; do not flood the log or audit trail
        self.failure = message
        log.error("paper runtime refresh failed; keeping the last good configuration: %s", message)
        try:
            with self.current.db.session() as s:
                AuditRepository(s).record(
                    "system",
                    "settings.apply_failed",
                    self.current.clock.now(),
                    "paper_settings",
                    str(self.version or 0),
                    {
                        "reason": "Paper settings or connections could not be applied; "
                        "the last good configuration remains in effect.",
                        "error": message,
                        "config_sha256": self.current.trading.sha256,
                    },
                )
        except Exception:  # the database may be the failure itself
            log.exception("could not audit the paper runtime refresh failure")

    def _refresh(self) -> AppContainer:
        version, trading = self.settings.resolve()
        previous = self.current
        credentials = PlatformCredentials(
            previous.db, previous.vault, previous.clock, "paper"
        ).snapshot()
        connections_changed = credentials.versions != previous.credential_versions
        # The installation file's fingerprint hashes its bytes and a validated
        # overlay's hashes the document, so an overlay that changes nothing has a new
        # fingerprint. Apply only when the configuration itself differs as well.
        changed = (
            previous.trading.sha256 != trading.sha256 and previous.trading.config != trading.config
        )
        replacement = (
            previous.reconfigured(trading, credentials=credentials)
            if changed or connections_changed
            else previous
        )
        # A first refresh that changes nothing is a process start, not an apply.
        if changed or (self.version is not None and version != self.version):
            with previous.db.session() as s:
                AuditRepository(s).record(
                    "system",
                    "settings.applied",
                    previous.clock.now(),
                    "paper_settings",
                    str(version),
                    {
                        "reason": "Apply validated paper settings before the next operation.",
                        "version": version,
                        "previous_sha256": previous.trading.sha256,
                        "config_sha256": trading.sha256,
                    },
                )
        if connections_changed:
            with previous.db.session() as s:
                AuditRepository(s).record(
                    "system",
                    "credentials.applied",
                    previous.clock.now(),
                    "platform_credential",
                    details={
                        "reason": "Apply the current vault-backed paper connections "
                        "before the next operation.",
                        "versions": dict(credentials.versions),
                    },
                )
        self.current, self.version = replacement, version
        return replacement
