"""A fresh paper worker stays healthy and picks up its saved connection without restarting."""

import threading
import time
from datetime import UTC, datetime

import httpx
import pytest
from cryptography.fernet import Fernet

from backend.container import AppContainer
from backend.core.clock import FixedClock
from backend.core.config import load_settings
from backend.core.credentials import PlatformCredentials
from backend.core.errors import ConfigurationError
from backend.core.leader import LeaderLock
from backend.database.models import AccountSnapshot, SetupState
from backend.database.repositories.system import AuditRepository
from backend.execution.runtime import PaperRuntime
from backend.execution.worker import TradingWorker
from backend.execution.worker_health import WorkerHealthServer, WorkerHeartbeat
from tests.fixtures.trading import rows


def _wait_for(predicate):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.02)
    pytest.fail("The setup-waiting worker did not make the expected progress.")


def test_fresh_worker_is_healthy_waiting_then_reconciles_saved_simulator_without_restart(
    db,
    tmp_path,
    loaded,
):
    with db.session() as s:
        s.delete(s.get(SetupState, 1))
    clock = FixedClock(datetime(2024, 7, 13, 16, tzinfo=UTC))
    settings = load_settings(
        _env_file=None,
        database_url=db.url,
        redis_url=None,
        credential_encryption_keys=Fernet.generate_key().decode(),
        simulated_broker_state_path=tmp_path / "paper-account.json",
    )
    with AppContainer.build(
        settings, trading=loaded, db=db, clock=clock, configure_logs=False
    ) as c:
        runtime = PaperRuntime(c)
        heartbeat = WorkerHeartbeat(60)
        worker = TradingWorker(
            db=db,
            trading_config=loaded,
            clock=clock,
            calendar=c.calendar,
            trading=None,
            ingestion=c.ingestion,
            reporter=c.reports,
            leader=LeaderLock(c.cache),
            heartbeat=heartbeat,
            reload_config=runtime.refresh,
            allow_unconfigured_paper=True,
            poll_seconds=0.02,
        )
        health = WorkerHealthServer(heartbeat, 0, host="127.0.0.1")
        stop = threading.Event()
        thread = threading.Thread(target=worker.run, args=(stop,))
        health.start()
        thread.start()
        try:
            _wait_for(lambda: heartbeat.status()[1]["passes"] >= 2)
            with httpx.Client(trust_env=False) as client:
                response = client.get(f"http://127.0.0.1:{health.port}/health")
                assert response.status_code == 200 and response.json()["passes"] >= 2
            with db.session() as s:
                assert len(AuditRepository(s).list(action="worker.waiting_for_setup")) == 1
            PlatformCredentials(db, c.vault, clock, "paper").save(
                "paper-broker",
                {"broker": "simulated"},
                expected_version=0,
                actor="test-admin",
                reason="Choose the persistent paper simulator in setup.",
            )
            _wait_for(lambda: bool(rows(db, AccountSnapshot)))
            assert thread.is_alive() and worker.trading.broker.paper
            assert not worker.trading.autopilot.status()["entries_allowed"]
            assert worker.trading.autopilot.status()["exits_allowed"]
            with db.session() as s:
                assert len(AuditRepository(s).list(action="worker.paper_connection_ready")) == 1
        finally:
            stop.set()
            thread.join(timeout=10)
            health.stop()
            assert not thread.is_alive()
            runtime.current.registry.close()
            if runtime.current.broker is not None:
                runtime.current.broker.close()


def test_unconfigured_worker_requires_explicit_paper_waiting_and_hot_refresh(db, clock, loaded):
    settings = load_settings(_env_file=None, database_url=db.url, redis_url=None)
    with AppContainer.build(
        settings, trading=loaded, db=db, clock=clock, configure_logs=False
    ) as c:
        with pytest.raises(ConfigurationError, match="hot runtime"):
            TradingWorker(
                db=db,
                trading_config=loaded,
                clock=clock,
                calendar=c.calendar,
                trading=None,
                ingestion=c.ingestion,
                reporter=c.reports,
                leader=LeaderLock(c.cache),
            )
