"""Atomic paper service-bundle refresh, preserving transports and credential keys."""

from __future__ import annotations

import threading

from backend.container import AppContainer
from backend.core.enums import TradingMode
from backend.database.repositories.system import AuditRepository
from backend.settings import PaperSettings


class PaperRuntime:
    def __init__(self, container: AppContainer):
        self.current = container
        self.base = container.trading
        self.version: int | None = None
        self._lock = threading.Lock()

    @property
    def settings(self) -> PaperSettings:
        c = self.current
        return PaperSettings(c.db, self.base, c.clock, c.settings.trading_mode.value)

    def refresh(self) -> AppContainer:
        if self.current.settings.trading_mode is not TradingMode.PAPER:
            return self.current
        with self._lock:
            version, trading = self.settings.resolve()
            previous = self.current
            changed = previous.trading.sha256 != trading.sha256
            replacement = previous.reconfigured(trading) if changed else previous
            if changed or (version != self.version and version > 0):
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
            self.current, self.version = replacement, version
            return replacement
