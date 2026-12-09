"""Account-bound, atomic, human-authorized paper-connection baselines."""

from dataclasses import replace
from datetime import timedelta

import httpx
import pytest
import respx
from cryptography.fernet import Fernet
from sqlalchemy import select

from backend.container import AppContainer
from backend.core.config import load_settings
from backend.core.credentials import PlatformCredentials
from backend.core.errors import LockNotAcquiredError, RiskControlStateError
from backend.core.vault import Vault
from backend.database.models import (
    AccountSnapshot,
    PaperResetRequest,
    PaperRun,
    Reconciliation,
    RiskState,
    SetupState,
)
from backend.database.repositories.paper_runs import active_run_id, rollover
from backend.database.repositories.system import AuditRepository
from backend.execution.paper_reset import PaperAccountReset
from backend.execution.runtime import PaperRuntime
from backend.execution.setup_connection import CONFIRMATION, PaperSetupConnection
from backend.risk.service import FlatPaperConnection, RiskService
from tests.fixtures.trading import rows

ACTOR = "test-admin"
REASON = "Connect a verified empty paper account and begin its own validation run."
FINGERPRINT = "a" * 64


@pytest.fixture
def connection(db, loaded, clock, calendar):
    risk = RiskService(db, loaded, clock, calendar, "paper")
    risk.record_account_snapshot(
        equity=100000,
        cash=100000,
        buying_power=100000,
        source="broker:simulated",
    )
    store = PlatformCredentials(db, Vault([Fernet.generate_key().decode()]), clock, "paper")
    with db.session() as s:
        version = store.save(
            "paper-broker",
            {"broker": "simulated"},
            expected_version=0,
            actor=ACTOR,
            reason=REASON,
            session=s,
        )
        run = rollover(
            s,
            broker="simulated",
            expected_run_id=0,
            label="Verified new account",
            actor=ACTOR,
            reason=REASON,
            now=clock.now(),
            account_fingerprint=FINGERPRINT,
        )
        evidence = FlatPaperConnection(
            broker="simulated",
            run_id=run.id,
            credential_version=version,
            account_fingerprint=FINGERPRINT,
            equity=25000,
            cash=25000,
            buying_power=25000,
            verified_at=clock.now(),
            positions=0,
            open_orders=0,
            gross_exposure=0,
        )
    return risk, store, evidence


def test_new_account_equity_rebases_without_an_old_account_drawdown_notification(connection, db):
    risk, _, evidence = connection
    with db.session() as s:
        rec_id = risk.start_paper_connection(s, evidence, actor=ACTOR, reason=REASON)
    with db.session() as s:
        state = s.get(RiskState, 1)
        assert state.daily_reference_equity == state.peak_equity == 25000
        assert not state.halted and not state.kill_switch
        rec = s.get(Reconciliation, rec_id)
        assert rec.status == "ok" and rec.account["verification"] == "read-only flat-account setup"
        assert rec.paper_run_id == evidence.run_id and not rec.positions
    snapshot = risk.record_account_snapshot(
        equity=25000,
        cash=25000,
        buying_power=25000,
        source="broker:simulated",
    )
    assert not snapshot.halted and snapshot.halt_triggered is None
    with pytest.raises(RiskControlStateError, match="account-bound"):
        with db.session() as s:
            risk.start_paper_connection(s, evidence, actor=ACTOR, reason=REASON)


@pytest.mark.parametrize(
    "changes",
    [
        {"verified_at": "stale"},
        {"account_fingerprint": "b" * 64},
        {"credential_version": 2},
        {"positions": 1},
        {"open_orders": 1},
        {"gross_exposure": 100},
        {"equity": float("nan")},
        {"run_id": 0},
    ],
)
def test_connection_baseline_refuses_stale_wrong_account_or_nonflat_evidence(
    connection, db, changes
):
    risk, _, evidence = connection
    if changes.get("verified_at") == "stale":
        changes = {"verified_at": risk.clock.now() - timedelta(minutes=6)}
    with pytest.raises(RiskControlStateError, match="account-bound"):
        with db.session() as s:
            risk.start_paper_connection(
                s,
                replace(evidence, **changes),
                actor=ACTOR,
                reason=REASON,
            )
    assert len(rows(db, AccountSnapshot)) == 1 and rows(db, Reconciliation) == []
    with db.session() as s:
        assert s.get(RiskState, 1).peak_equity == 100000


def test_connection_baseline_refuses_live_system_and_kill_switch_without_clearing_it(
    connection, db
):
    risk, _, evidence = connection
    risk.account_mode = "live"
    with pytest.raises(RiskControlStateError, match="paper-only"):
        with db.session() as s:
            risk.start_paper_connection(s, evidence, actor=ACTOR, reason=REASON)
    risk.account_mode = "paper"
    with pytest.raises(RiskControlStateError, match="human administrator"):
        with db.session() as s:
            risk.start_paper_connection(s, evidence, actor="system", reason=REASON)
    risk.activate_kill_switch(ACTOR, "Review the paper account before any connection changes.")
    with pytest.raises(RiskControlStateError, match="kill switch"):
        with db.session() as s:
            risk.start_paper_connection(s, evidence, actor=ACTOR, reason=REASON)
    assert rows(db, Reconciliation) == []
    with db.session() as s:
        assert s.get(RiskState, 1).kill_switch
        assert s.get(RiskState, 1).peak_equity == 100000


def test_connection_credentials_run_and_risk_baseline_roll_back_together(connection, db):
    risk, store, evidence = connection
    with pytest.raises(RuntimeError, match="activation interrupted"):
        with db.session() as s:
            version = store.save(
                "paper-broker",
                {"broker": "simulated"},
                expected_version=1,
                actor=ACTOR,
                reason=REASON,
                session=s,
            )
            run = rollover(
                s,
                broker="simulated",
                expected_run_id=evidence.run_id,
                label="Interrupted connection",
                actor=ACTOR,
                reason=REASON,
                now=risk.clock.now(),
                account_fingerprint=FINGERPRINT,
            )
            risk.start_paper_connection(
                s,
                replace(evidence, run_id=run.id, credential_version=version),
                actor=ACTOR,
                reason=REASON,
            )
            raise RuntimeError("activation interrupted")
    assert store.versions() == (("paper-broker", 1),)
    assert rows(db, Reconciliation) == []
    with db.session() as s:
        assert active_run_id(s, "paper", "simulated") == evidence.run_id
        assert s.get(RiskState, 1).peak_equity == 100000


@pytest.fixture
def unconfigured(db, loaded, clock, tmp_path):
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
        yield c


def activate(c, kind="simulated", **overrides):
    with c.db.session() as s:
        setup = s.get(SetupState, 1)
        runs = {
            run.broker: run.id
            for run in s.scalars(select(PaperRun).where(PaperRun.ended_at.is_(None)))
        }
    values = {
        "expected_credential_version": dict(c.credential_versions).get("paper-broker", 0),
        "expected_setup_version": setup.version if setup is not None else 0,
        "expected_runs": runs,
        "actor": ACTOR,
        "reason": REASON,
        "confirmation": CONFIRMATION,
    }
    values.update(overrides)
    return PaperSetupConnection(c).connect(kind, **values)


def test_activation_connects_persistent_simulator_and_requires_setup_review(unconfigured, db):
    c = unconfigured
    result = activate(c)
    runtime = PaperRuntime(c)
    current = runtime.refresh()
    try:
        assert current.trader is not None and current.trader.broker.paper
        assert result["credential_version"] == 1 and result["equity"] == 100000
        assert not current.autopilot.status()["entries_allowed"]
        with db.session() as s:
            assert s.get(SetupState, 1).completed_at is None
            assert s.get(SetupState, 1).progress == {"broker": False}
            run = s.get(PaperRun, result["paper_run_id"])
            assert run.account_fingerprint is not None and len(run.account_fingerprint) == 64
            assert len(AuditRepository(s).list(action="paper_connection.activated")) == 1
        assert current.trader.reconcile().status == "ok"
        assert not current.autopilot.status()["entries_allowed"]
    finally:
        current.registry.close()
        if current.broker is not None:
            current.broker.close()


def test_changed_remote_account_cannot_contaminate_the_verified_runs_equity(
    unconfigured, db, monkeypatch
):
    c = unconfigured
    activate(c)
    current = PaperRuntime(c).refresh()
    try:
        original = current.broker.get_account()
        snapshots = len(rows(db, AccountSnapshot))
        monkeypatch.setattr(
            current.broker,
            "get_account",
            lambda: replace(original, account_id="SIM-replaced-account", equity=1500),
        )
        result = current.trader.reconcile()
        assert result.status == "failed" and "identity changed" in result.error
        assert len(rows(db, AccountSnapshot)) == snapshots
        assert not current.autopilot.status()["entries_allowed"]
        with db.session() as s:
            risk = s.get(RiskState, 1)
            assert risk.peak_equity == 100000 and not risk.halted
    finally:
        current.registry.close()
        current.broker.close()


@pytest.mark.parametrize(
    "changed",
    [
        {"expected_setup_version": 999},
        {"expected_runs": {"simulated": 999}},
    ],
)
def test_activation_conflicts_never_commit_credentials_run_or_baseline(unconfigured, db, changed):
    c = unconfigured
    with pytest.raises(LockNotAcquiredError, match="changed"):
        activate(c, **changed)
    assert PlatformCredentials(db, c.vault, c.clock, "paper").versions() == ()
    assert rows(db, PaperRun) == [] and rows(db, AccountSnapshot) == []
    with db.session() as s:
        assert len(AuditRepository(s).list(action="paper_connection.refused")) == 1


def test_activation_losing_its_lock_after_baseline_rolls_everything_back(
    unconfigured, db, monkeypatch
):
    c = unconfigured
    start = c.risk.start_paper_connection

    def lose_lock(*args, **kwargs):
        result = start(*args, **kwargs)
        c.cache.delete("lock:trading:cycle")
        return result

    monkeypatch.setattr(c.risk, "start_paper_connection", lose_lock)
    with pytest.raises(LockNotAcquiredError, match="lost its lock"):
        activate(c)
    assert rows(db, PaperRun) == [] and rows(db, AccountSnapshot) == []
    assert PlatformCredentials(db, c.vault, c.clock, "paper").versions() == ()
    with db.session() as s:
        assert s.get(SetupState, 1).completed_at is not None
        assert AuditRepository(s).list(action="paper_connection.activated") == []


@respx.mock
def test_switching_accounts_archives_runs_and_can_return_to_a_previous_broker(unconfigured, db):
    c = unconfigured
    paper = "https://paper-api.alpaca.markets/v2"
    respx.get(f"{paper}/account").mock(
        return_value=httpx.Response(
            200,
            json={
                "id": "test-distinct-alpaca-account",
                "status": "ACTIVE",
                "currency": "USD",
                "equity": "25000",
                "cash": "25000",
                "buying_power": "25000",
            },
        )
    )
    respx.get(f"{paper}/positions").mock(return_value=httpx.Response(200, json=[]))
    respx.get(f"{paper}/orders").mock(return_value=httpx.Response(200, json=[]))
    respx.get(f"{paper}/clock").mock(
        return_value=httpx.Response(
            200,
            json={
                "timestamp": c.clock.now().isoformat(),
                "is_open": False,
                "next_open": (c.clock.now() + timedelta(days=1)).isoformat(),
                "next_close": (c.clock.now() + timedelta(days=1, hours=6)).isoformat(),
            },
        )
    )
    runtime = PaperRuntime(c)
    bundles = []
    try:
        first = activate(c)
        simulated = runtime.refresh()
        bundles.append(simulated)
        second = activate(
            simulated, "alpaca", key_id="dummy-paper-key-id", secret_key="dummy-paper-secret"
        )
        alpaca = runtime.refresh()
        bundles.append(alpaca)
        assert alpaca.trader.reconcile().status == "ok"
        with db.session() as s:
            assert s.get(RiskState, 1).peak_equity == 25000 and not s.get(RiskState, 1).halted
        third = activate(alpaca)
        returned = runtime.refresh()
        bundles.append(returned)
        assert len({first["paper_run_id"], second["paper_run_id"], third["paper_run_id"]}) == 3
        with db.session() as s:
            assert active_run_id(s, "paper", "alpaca") is None
            assert active_run_id(s, "paper", "simulated") == third["paper_run_id"]
            assert s.get(RiskState, 1).peak_equity == 100000 and not s.get(RiskState, 1).halted
            assert s.get(PaperRun, first["paper_run_id"]).ended_at is not None
            assert s.get(PaperRun, second["paper_run_id"]).ended_at is not None
        for stale in (simulated, alpaca):
            with pytest.raises(RiskControlStateError, match="connection changed"):
                stale.trader.reconcile()
            with pytest.raises(RiskControlStateError, match="connection changed"):
                PaperAccountReset(stale.trader, stale.reports)._request(
                    "00000000-0000-0000-0000-000000000001",
                    first["paper_run_id"],
                    "Stale request",
                    ACTOR,
                    REASON,
                )
        assert rows(db, PaperResetRequest) == []
    finally:
        for bundle in bundles:
            bundle.registry.close()
            if bundle.broker is not None:
                bundle.broker.close()
