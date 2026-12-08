"""Disposable, loopback-only browser fixture. All market data/signals are SYNTHETIC."""

from __future__ import annotations

import os
import secrets
import socket
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import uvicorn
from cryptography.fernet import Fernet

from backend.api.app import create_app
from backend.container import AppContainer
from backend.core.calendar import TradingCalendar
from backend.core.clock import FixedClock
from backend.core.config import (
    DEFAULT_TRADING_CONFIG,
    Settings,
    load_settings,
    load_trading_config,
)
from backend.core.enums import Capability
from backend.core.provenance import document_fingerprint
from backend.database.bootstrap import ensure_default_admin
from backend.database.session import Database, run_migrations
from backend.strategies.base import Strategy, StrategyOutput
from tests.fixtures import random_walk_frame, start_for, store_frame
from tests.fixtures.trading import LAST_SESSION, NOW, sig


def main() -> None:
    names = {name.lower() for name in Settings.model_fields}
    for field in Settings.model_fields.values():
        names.update(
            alias.lower()
            for alias in (field.alias, field.validation_alias)
            if isinstance(alias, str)
        )
    for key in list(os.environ):
        if key.lower() in names:
            del os.environ[key]
    with TemporaryDirectory(prefix="ats-browser-") as directory:
        root = Path(directory)
        settings = load_settings(
            _env_file=None,
            database_url=f"sqlite:///{root / 'browser.db'}",
            redis_url=None,
            jwt_secret=secrets.token_urlsafe(48),
            model_signing_key=secrets.token_urlsafe(48),
            credential_encryption_keys=Fernet.generate_key().decode(),
            environment="test",
            trading_mode="paper",
            live_trading_enabled=False,
            broker="none",
            csv_data_dir=root,
            simulated_broker_state_path=root / "paper.json",
        )
        run_migrations(settings.database_url)
        db, clock, calendar = Database(settings.database_url), FixedClock(NOW), TradingCalendar()
        ensure_default_admin(db, clock)
        closes = {}
        for index, symbol in enumerate(("AAA", "SPY")):
            frame = random_walk_frame(
                calendar, 120, seed=index + 3, start=start_for(calendar, LAST_SESSION, 120)
            )
            store_frame(db, symbol, frame, NOW)
            closes[symbol] = float(frame["close"].iloc[-1])
        loaded = load_trading_config(DEFAULT_TRADING_CONFIG)
        config = loaded.config.model_copy(
            update={
                "universe": loaded.config.universe.model_copy(update={"symbols": ["AAA"]}),
                "regime": loaded.config.regime.model_copy(update={"enabled": False}),
                "data": loaded.config.data.model_copy(update={"routing": {Capability.BARS: "csv"}}),
            }
        )
        loaded = loaded.model_copy(
            update={
                "config": config,
                "sha256": document_fingerprint(config.model_dump(mode="json")),
            }
        )
        container = AppContainer.build(
            settings, trading=loaded, db=db, clock=clock, configure_logs=False
        )

        def synthetic_strategy(strategy, context):
            if strategy.name != "trend_following":
                return StrategyOutput()
            signal = replace(
                sig(calendar, closes, "AAA", strategy=strategy.name),
                strategy_version=strategy.version,
                params_hash=strategy.params_hash,
                as_of=context.as_of,
                reason="Deterministic SYNTHETIC browser fixture; not market evidence.",
            )
            return StrategyOutput(signals=[signal])

        app = create_app(container)
        try:
            # Only the advisory strategy output is fixed; real signal persistence,
            # sealed risk approvals, order submission and reconciliation still run.
            with patch.object(Strategy, "run", synthetic_strategy), socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                sock.listen(128)
                print(f"E2E_API_PORT={sock.getsockname()[1]}", flush=True)
                uvicorn.Server(
                    uvicorn.Config(app, log_level="warning", timeout_graceful_shutdown=3)
                ).run(sockets=[sock])
        finally:
            current = app.state.paper_runtime.current
            if current.broker is not None and current.broker is not container.broker:
                current.broker.close()
            if current.registry is not container.registry:
                current.registry.close()
            container.close()


if __name__ == "__main__":
    main()
