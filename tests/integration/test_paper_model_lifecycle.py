"""Model policy uses explicit registry fixtures; these are not real-market results."""

from copy import deepcopy
from datetime import timedelta
from unittest.mock import Mock

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import select

from backend.ai.monitoring import PredictionMonitor
from backend.core.enums import TradingMode
from backend.core.errors import LockNotAcquiredError, ModelRegistryError
from backend.database.models import AuditEvent, MLModel, MLModelComparison
from backend.database.repositories.system import AuditRepository
from backend.database.session import MIGRATIONS_DIR
from backend.execution.model_maintenance import PaperModelMaintenance
from backend.execution.schedule import WorkerSchedule
from tests.integration.test_ai_service import NOW, SYMBOLS, config, service
from tests.integration.test_ai_service import ar_bars as ar_bars


@pytest.fixture
def paper_ai(db, calendar):
    ai = service(db, calendar, config(weekly_maintenance_enabled=True, auto_promote_in_paper=True))
    ai.mode = TradingMode.PAPER
    return ai


@pytest.mark.parametrize(
    "mode,weekly,automatic",
    [
        (TradingMode.LIVE, True, True),
        (None, True, True),
        (TradingMode.PAPER, False, True),
        (TradingMode.PAPER, True, False),
    ],
)
def test_automatic_promotion_refuses_before_artifact_or_database_mutation(
    db,
    calendar,
    monkeypatch,
    mode,
    weekly,
    automatic,
):
    ai = service(
        db,
        calendar,
        config(
            weekly_maintenance_enabled=weekly,
            auto_promote_in_paper=automatic,
        ),
    )
    ai.mode = mode
    artifact = Mock(side_effect=AssertionError("must refuse before artifact access"))
    monkeypatch.setattr(ai, "_artifact", artifact)
    with pytest.raises(ModelRegistryError, match="opt-in and paper-only"):
        ai.promote_paper_challenger(123)
    artifact.assert_not_called()
    with db.session() as s:
        assert list(s.scalars(select(AuditEvent))) == []
    assert ai.reconfigured(ai.trading).mode is mode


def evidence():
    provenance = {
        "synthetic_data": False,
        "providers": {"alpaca": 1000},
        "fingerprint_sha256": "a" * 64,
    }
    candidate = MLModel(
        id=2,
        signing_key_persistent=True,
        validation_passed=True,
        calibrated=True,
        kind="classification",
        data=deepcopy(provenance),
        created_at=NOW,
        trained_as_of=NOW,
    )
    champion = MLModel(
        id=1,
        promoted_at=NOW,
        created_at=NOW,
        trained_as_of=NOW,
        data=deepcopy(provenance),
    )
    comparison = MLModelComparison(
        rows=1000,
        folds=3,
        created_at=NOW,
        data=deepcopy(provenance),
        details={
            "notes": [],
            "challenger": {"pooled": {"model": {"ece": 0.02, "brier": 0.1}}},
            "champion": {"pooled": {"model": {"ece": 0.04, "brier": 0.2}}},
        },
    )
    return candidate, champion, comparison


@pytest.mark.parametrize(
    "defect",
    [
        None,
        "synthetic_candidate",
        "synthetic_champion",
        "synthetic_comparison",
        "missing_flag",
        "unknown_provider",
        "untrusted_provider",
        "missing_fingerprint",
        "different_fingerprint",
        "revision_notes",
        "regression",
        "uncalibrated",
        "unvalidated",
        "ephemeral",
        "no_champion",
        "small_sample",
        "one_fold",
        "future_training",
        "future_comparison",
        "future_promotion",
        "future_champion",
        "no_champion_observations",
        "champion_drift",
        "candidate_drift",
        "ece_boundary",
        "brier_boundary",
        "missing_metric",
        "nan_metric",
    ],
)
def test_paper_promotion_requires_all_evidence_in_same_transaction(
    paper_ai,
    db,
    monkeypatch,
    defect,
):
    candidate, champion, comparison = evidence()
    if defect == "synthetic_candidate":
        candidate.data["synthetic_data"] = True
    elif defect == "synthetic_champion":
        champion.data["providers"] = {"synthetic_test": 1000}
    elif defect == "synthetic_comparison":
        comparison.data["synthetic_data"] = True
    elif defect == "missing_flag":
        candidate.data.pop("synthetic_data")
    elif defect == "unknown_provider":
        candidate.data["providers"] = {}
    elif defect == "untrusted_provider":
        candidate.data["providers"] = {"unknown": 1000}
    elif defect == "missing_fingerprint":
        candidate.data.pop("fingerprint_sha256")
        comparison.data.pop("fingerprint_sha256")
    elif defect == "different_fingerprint":
        comparison.data["fingerprint_sha256"] = "b" * 64
    elif defect == "revision_notes":
        comparison.details["notes"] = ["revised bars"]
    elif defect in ("regression", "uncalibrated", "unvalidated", "ephemeral"):
        setattr(
            candidate,
            {
                "regression": "kind",
                "uncalibrated": "calibrated",
                "unvalidated": "validation_passed",
                "ephemeral": "signing_key_persistent",
            }[defect],
            "regression" if defect == "regression" else False,
        )
    elif defect == "no_champion":
        champion = None
    elif defect == "small_sample":
        comparison.rows = paper_ai.ai.validation.min_oos_samples - 1
    elif defect == "one_fold":
        comparison.folds = 1
    elif defect == "future_training":
        candidate.trained_as_of = NOW + timedelta(seconds=1)
    elif defect == "future_comparison":
        comparison.created_at = NOW + timedelta(seconds=1)
    elif defect == "future_promotion":
        champion.promoted_at = NOW + timedelta(seconds=1)
    elif defect == "future_champion":
        champion.trained_as_of = NOW + timedelta(seconds=1)
    elif defect in ("ece_boundary", "brier_boundary", "missing_metric", "nan_metric"):
        metric = "brier" if defect == "brier_boundary" else "ece"
        comparison.details["challenger"]["pooled"]["model"][metric] = (
            None
            if defect == "missing_metric"
            else float("nan")
            if defect == "nan_metric"
            else comparison.details["champion"]["pooled"]["model"][metric]
            * (1 - paper_ai.ai.paper_promotion_margin)
        )

    def report(self, model_id, *, session=None):
        assert session is not None
        return [
            {
                "resolved": 0 if defect == "no_champion_observations" else 1000,
                "drift": ["alert"]
                if (
                    (defect == "champion_drift" and model_id == 1)
                    or (defect == "candidate_drift" and model_id == 2)
                )
                else [],
            }
        ]

    monkeypatch.setattr(PredictionMonitor, "report", report)
    with db.session() as s:
        if defect is None:
            paper_ai._paper_promotion_checks(s, candidate, champion, comparison)
        else:
            with pytest.raises(ModelRegistryError):
                paper_ai._paper_promotion_checks(s, candidate, champion, comparison)


def test_weekly_job_refuses_live_and_lost_leadership(paper_ai):
    job = PaperModelMaintenance(paper_ai, can_run=lambda: False, progress=lambda: None)
    with pytest.raises(LockNotAcquiredError):
        job.run(NOW)
    paper_ai.mode = TradingMode.LIVE
    with pytest.raises(ModelRegistryError, match="paper-only"):
        job.run(NOW)
    with pytest.raises(ModelRegistryError, match="refuses live"):
        paper_ai.rollback_paper("direction-5d", "admin", "reviewed rollback", expected_model_id=1)


def test_guarded_registry_transition_is_atomic_and_rollback_rejects_stale_review(
    paper_ai,
    db,
    monkeypatch,
):
    """Invented policy metadata tests transactions, not performance or signed loading."""
    candidate, _champion, comparison = evidence()
    with db.session() as s:
        for version in (1, 2):
            s.add(
                MLModel(
                    name="policy-fixture",
                    version=version,
                    target="direction",
                    horizon=5,
                    kind="classification",
                    algorithm="gbm",
                    feature_set="tech-v1",
                    status="production" if version == 1 else "candidate",
                    calibrated=True,
                    spec={},
                    data=deepcopy(candidate.data),
                    evaluation={},
                    validation={},
                    validation_passed=True,
                    artifact=b"policy fixture, never deserialized",
                    artifact_sha256="0" * 64,
                    artifact_signature="0" * 64,
                    signing_key_persistent=True,
                    trained_as_of=NOW,
                    created_by="policy-fixture",
                    created_at=NOW,
                    approved_by="admin" if version == 1 else None,
                    approved_at=NOW if version == 1 else None,
                    promoted_by="admin" if version == 1 else None,
                    promoted_at=NOW if version == 1 else None,
                )
            )
        s.flush()
        models = list(s.scalars(select(MLModel).order_by(MLModel.version)))
        old, new = models[0].id, models[1].id
        comparison.name = "policy-fixture"
        comparison.champion_id, comparison.challenger_id = old, new
        comparison.primary_metric = "log_loss"
        comparison.challenger_loss, comparison.champion_loss = 0.3, 0.4
        comparison.baseline_loss, comparison.improvement = 0.5, 0.25
        comparison.challenger_better, comparison.created_by = True, "policy-fixture"
        s.add(comparison)
    monkeypatch.setattr(paper_ai, "_artifact", lambda _: None)
    monkeypatch.setattr(
        PredictionMonitor,
        "report",
        lambda *a, **kw: [
            {
                "resolved": 1000,
                "drift": [],
            }
        ],
    )
    real_record = AuditRepository.record

    def failing_record(self, actor, action, *args, **kwargs):
        if action == "ai.model_promoted":
            raise RuntimeError("Injected final audit failure")
        return real_record(self, actor, action, *args, **kwargs)

    monkeypatch.setattr(AuditRepository, "record", failing_record)
    with pytest.raises(RuntimeError, match="audit failure"):
        paper_ai.promote_paper_challenger(new)
    assert paper_ai.get_model(new)["status"] == "candidate"
    assert paper_ai.get_model(new)["approved_by"] is None
    assert paper_ai.get_model(old)["status"] == "production"
    monkeypatch.setattr(AuditRepository, "record", real_record)
    promoted = paper_ai.promote_paper_challenger(new)
    assert promoted["status"] == "production" and promoted["approved_by"] == "system"
    assert promoted["replaces_id"] == old
    with pytest.raises(ModelRegistryError, match="changed"):
        paper_ai.rollback_paper(
            "policy-fixture", "admin", "Review stale champion", expected_model_id=old
        )
    restored = paper_ai.rollback_paper(
        "policy-fixture",
        "admin",
        "Restore reviewed champion",
        expected_model_id=new,
    )
    assert restored["id"] == old and paper_ai.get_model(new)["status"] == "retired"


def test_weekly_job_reports_missing_fresh_data_once_and_audits(paper_ai, db):
    job = PaperModelMaintenance(paper_ai, can_run=lambda: True, progress=lambda: None)
    status, summary = job.run(NOW)
    assert status == "partial" and summary["models"] == []
    assert "No symbols" in summary["error"]
    with db.session() as s:
        event = s.scalar(
            select(AuditEvent).where(
                AuditEvent.action == "ai.paper_maintenance_completed",
            )
        )
        assert event.actor == "system" and event.details["reason"]


def test_weekly_slot_survives_holiday_and_dst(paper_ai, db, calendar):
    schedule = WorkerSchedule(db, paper_ai.config, calendar, "paper")
    from datetime import date

    assert schedule.maintenance_slot(date(2024, 9, 6)) == schedule.maintenance_ready(
        date(2024, 9, 3)
    )
    assert schedule.maintenance_slot(date(2024, 11, 4)).hour == 23
    assert schedule.maintenance_slot(date(2024, 3, 11)).hour == 22


def test_model_job_migration_round_trip_matches_orm(db):
    cfg = Config()
    cfg.set_main_option("script_location", str(MIGRATIONS_DIR))
    cfg.set_main_option("sqlalchemy.url", db.url.replace("%", "%%"))
    command.downgrade(cfg, "0024")
    command.upgrade(cfg, "head")
    command.check(cfg)


def test_real_purged_suite_registers_synthetic_challengers_but_never_promotes(
    db,
    calendar,
    ar_bars,
):
    loaded = config(
        weekly_maintenance_enabled=True,
        auto_promote_in_paper=True,
        horizon_suite={"algorithm": "gbm"},
    )
    raw = loaded.config.model_dump()
    raw["universe"]["symbols"] = SYMBOLS
    from backend.core.config import TradingConfig

    loaded = loaded.model_copy(update={"config": TradingConfig.model_validate(raw)})
    ai = service(db, calendar, loaded)
    ai.mode = TradingMode.PAPER
    checkpoints = []
    job = PaperModelMaintenance(
        ai,
        can_run=lambda: True,
        progress=lambda: checkpoints.append(True),
    )
    status, summary = job.run(NOW)
    assert status == "succeeded", summary
    assert len(summary["models"]) == 12
    models = ai.list_models(limit=100)
    assert len(models) == 12 and {m["horizon"] for m in models} == {2, 5, 10}
    assert all(m["status"] == "candidate" and m["synthetic_data"] for m in models)
    assert all("promotion_refused" in row for row in summary["models"])
    assert len(checkpoints) >= 24 and ai.production() == []
    for model in models:
        detail = ai.get_model(model["id"])
        assert detail["evaluation"]["folds"] and detail["evaluation"]["pooled"]["folds"] == 3
