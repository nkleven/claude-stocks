from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import delete

from backend.core.errors import LockNotAcquiredError, RiskControlStateError
from backend.core.setup import SetupProgressService
from backend.database.models import SetupState
from backend.database.repositories.system import AuditRepository


@pytest.fixture
def progress(db, clock):
    with db.session() as s:
        s.execute(delete(SetupState))
    return SetupProgressService(db, clock, "paper")


def acknowledge(progress, *, section="mfa", version=0, skipped=True):
    return progress.acknowledge(
        section,
        skipped=skipped,
        expected_version=version,
        actor="test-admin",
        reason="Review this step in guided paper setup.",
    )


def test_setup_progress_is_resumable_audited_and_never_completes_itself(progress, db):
    assert progress.status().version == 0
    acknowledge(progress)
    state = acknowledge(progress, section="broker", skipped=False, version=1)
    resumed = SetupProgressService(db, progress.clock, "paper").status()
    assert resumed == state and state.progress == {"mfa": True, "broker": False}
    assert state.completed_at is None
    with db.session() as s:
        events = AuditRepository(s).list(action="setup.step_acknowledged")
        assert len(events) == 2 and all(e.actor == "test-admin" for e in events)
        assert {e.details["version"] for e in events} == {1, 2}
    with pytest.raises(LockNotAcquiredError):
        acknowledge(progress, section="providers", version=1)
    assert progress.status() == resumed


@pytest.mark.parametrize("existing", [False, True])
def test_setup_concurrent_acknowledgements_cannot_overwrite_a_step(progress, existing):
    version = acknowledge(progress).version if existing else 0

    def attempt(section):
        try:
            acknowledge(progress, section=section, version=version)
            return "saved"
        except LockNotAcquiredError:
            return "conflict"

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(attempt, ["providers", "notifications"])) == ["conflict", "saved"]
    state = progress.status()
    assert state.version == version + 1 and len(state.progress) == version + 1


def test_setup_rejects_live_changes_skipping_required_steps_and_reediting_completed_setup(
    progress,
    db,
):
    live = SetupProgressService(db, progress.clock, "live")
    with pytest.raises(RiskControlStateError, match="paper"):
        acknowledge(live)
    with pytest.raises(ValueError, match="cannot be skipped"):
        acknowledge(progress, section="broker")
    assert progress.status().version == 0
    acknowledge(progress)
    with db.session() as s:
        s.get(SetupState, 1).completed_at = progress.clock.now()
    with pytest.raises(LockNotAcquiredError):
        acknowledge(progress, section="providers", version=1)
    assert progress.status().version == 1
