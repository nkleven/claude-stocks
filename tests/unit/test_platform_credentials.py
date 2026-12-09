from concurrent.futures import ThreadPoolExecutor

import pytest
from cryptography.fernet import Fernet

from backend.core.credentials import PlatformCredentials
from backend.core.errors import ConfigurationError, LockNotAcquiredError, RiskControlStateError
from backend.core.vault import Vault, VaultError
from backend.database.models import PlatformSecret
from backend.database.repositories.system import AuditRepository


@pytest.fixture
def credentials(db, clock):
    return PlatformCredentials(db, Vault([Fernet.generate_key().decode()]), clock, "paper")


def save(credentials, value="dummy-paper-key-for-storage-test", *, version=0):
    return credentials.save(
        "paper-broker",
        {"key_id": value},
        expected_version=version,
        actor="test-admin",
        reason="Connect the operator-selected paper account.",
    )


def test_credentials_encrypt_and_bind_name_version_and_redact_audits(credentials, db):
    key = "dummy-paper-key-for-storage-test"
    assert save(credentials, key) == 1
    entry = credentials.read("paper-broker")
    assert entry.values == {"key_id": key} and key not in repr(entry)
    with db.session() as s:
        row = s.get(PlatformSecret, "paper-broker")
        ciphertext = row.ciphertext
        assert key not in ciphertext
        assert key not in repr([e.details for e in AuditRepository(s).list()])
    assert save(credentials, "dummy-new-paper-key-for-storage-test", version=1) == 2
    with db.session() as s:
        s.get(PlatformSecret, "paper-broker").ciphertext = ciphertext
    with pytest.raises(VaultError):
        credentials.read("paper-broker")


def test_clearing_does_not_reuse_a_connection_version(credentials):
    save(credentials)
    assert (
        credentials.save(
            "paper-broker",
            None,
            expected_version=1,
            actor="test-admin",
            reason="Disconnect this paper account before choosing another.",
        )
        == 2
    )
    assert credentials.read("paper-broker") is None
    assert credentials.versions() == (("paper-broker", 2),)
    with pytest.raises(LockNotAcquiredError):
        save(credentials, version=0)
    assert save(credentials, version=2) == 3


@pytest.mark.parametrize("existing", [False, True])
def test_concurrent_credentials_updates_have_one_winner(credentials, existing):
    version = save(credentials) if existing else 0

    def attempt(number):
        try:
            save(credentials, f"dummy-competing-paper-key-{number}", version=version)
            return "saved"
        except LockNotAcquiredError:
            return "conflict"

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(attempt, range(2))) == ["conflict", "saved"]


def test_setup_credential_writes_refuse_live_and_ephemeral_vaults(credentials, db, clock):
    live = PlatformCredentials(db, credentials.vault, clock, "live")
    with pytest.raises(RiskControlStateError, match="paper"):
        save(live)
    ephemeral = PlatformCredentials(
        db, Vault([Fernet.generate_key().decode()], persistent=False), clock, "paper"
    )
    with pytest.raises(ConfigurationError, match="Persistent"):
        save(ephemeral)
    assert credentials.versions() == ()
    with db.session() as s:
        assert AuditRepository(s).list() == []


def test_credential_write_and_audit_join_the_callers_atomic_transaction(credentials, db):
    with pytest.raises(RuntimeError, match="activation failed"):
        with db.session() as s:
            credentials.save(
                "paper-broker",
                {"key_id": "dummy-uncommitted-connection"},
                expected_version=0,
                actor="test-admin",
                reason="Connect a verified paper account.",
                session=s,
            )
            assert s.get(PlatformSecret, "paper-broker").version == 1
            raise RuntimeError("activation failed")
    assert credentials.read("paper-broker") is None
    with db.session() as s:
        assert AuditRepository(s).list() == []


def test_snapshot_binds_exact_values_and_versions_including_cleared_revisions(credentials):
    save(credentials, "dummy-first-credential")
    before = credentials.snapshot()
    save(credentials, "dummy-second-credential", version=1)
    assert before.versions == (("paper-broker", 1),)
    assert before.saved[0].values == {"key_id": "dummy-first-credential"}
    assert "dummy-first-credential" not in repr(before)
    credentials.save(
        "paper-broker",
        None,
        expected_version=2,
        actor="test-admin",
        reason="Clear a disconnected paper account.",
    )
    after = credentials.snapshot()
    assert after.versions == (("paper-broker", 3),) and after.saved == ()
