"""Model training, the registry workflow and predictions against the database.

SYNTHETIC DATA ONLY: AR(1) bars with an injected, known effect (so a model can
pass validation) and random walks (so one cannot). Validation is configured to
accept synthetic data here (``allow_synthetic_data``), which production configs
must never do; one test checks that the default refuses it.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from backend.ai.service import AIService
from backend.core.clock import FixedClock
from backend.core.config import (
    DEFAULT_TRADING_CONFIG,
    LoadedTradingConfig,
    TradingConfig,
    load_trading_config,
)
from backend.core.errors import ModelArtifactError, ModelRegistryError
from backend.database.models import MLModel
from backend.database.repositories.system import AuditRepository
from tests.fixtures import ar1_frame, random_walk_frame, start_for, store_frame

NOW = datetime(2024, 7, 10, 22, 0, tzinfo=UTC)
LAST = date(2024, 7, 10)
SYMBOLS = [f"AR{i}" for i in range(6)]
KEY = b"k" * 32


def config(**ai) -> LoadedTradingConfig:
    base = load_trading_config(DEFAULT_TRADING_CONFIG).config.model_dump()
    base["ai"] = {
        "walk_forward": {
            "n_splits": 3,
            "min_train_sessions": 150,
            "test_sessions": 40,
            "embargo_sessions": 2,
        },
        "calibration": {"method": "platt"},
        "validation": {"min_oos_samples": 300, "allow_synthetic_data": True},
        **ai,
    }
    return LoadedTradingConfig(
        config=TradingConfig.model_validate(base), path="test", sha256="test"
    )


def service(db, calendar, loaded=None, key=KEY, now=NOW) -> AIService:
    return AIService(db, loaded or config(), FixedClock(now), calendar, key, True)


@pytest.fixture
def ai(db, calendar) -> AIService:
    return service(db, calendar)


@pytest.fixture
def ar_bars(db, calendar):
    start = start_for(calendar, LAST, 420)
    for i, symbol in enumerate(SYMBOLS):
        store_frame(db, symbol, ar1_frame(calendar, 420, phi=-0.3, seed=200 + i, start=start), NOW)
    return calendar.sessions(start, LAST)


def train(ai: AIService, sessions, algorithm="logistic", **kw):
    plan = ai.plan(
        target="direction",
        horizon=1,
        algorithm=algorithm,
        start=sessions[0],
        end=sessions[-2],
        symbols=kw.pop("symbols", SYMBOLS),
        **kw,
    )
    return ai.train(plan, "trader").model


def audit_actions(db) -> list[str]:
    with db.session() as s:
        return [e.action for e in reversed(AuditRepository(s).list()) if e.action.startswith("ai.")]


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("created_at", NOW + timedelta(seconds=1)),
        ("trained_as_of", NOW + timedelta(seconds=1)),
        ("promoted_at", NOW + timedelta(seconds=1)),
        ("promoted_at", None),
        ("status", "candidate"),
        ("validation_passed", False),
        (None, None),
    ],
)
def test_forecast_requires_validated_point_in_time_production_model(ai, monkeypatch, field, value):
    metadata = {
        "id": 1,
        "status": "production",
        "validation_passed": True,
        "created_at": NOW - timedelta(days=2),
        "trained_as_of": NOW - timedelta(days=2),
        "promoted_at": NOW - timedelta(days=1),
    }
    if field:
        metadata[field] = value
    monkeypatch.setattr(
        ai,
        "predict",
        lambda *args, **kwargs: {
            "model": metadata,
            "probability": 0.6,
            "value": 0.01,
            "features": {"momentum": {"value": 0.02}},
            "explanation": {"method": "test fixture"},
        },
    )
    forecast = ai.forecast("AAPL", NOW)
    if field:
        assert not forecast["available"]
        assert forecast["errors"] and not forecast["features"] and not forecast["explanations"]
        assert all(h["probability_up"] is None for h in forecast["horizons"])
    else:
        assert forecast["available"] and not forecast["errors"]
        assert forecast["explanations"] and forecast["features"]
        assert all(h["probability_up"] == 0.6 for h in forecast["horizons"])


# -- planning -------------------------------------------------------------------------------


def test_plan_validation(ai, ar_bars):
    s = ar_bars
    with pytest.raises(ValueError, match="unknown target"):
        ai.plan(target="profit", algorithm="logistic", start=s[0], end=s[-1])
    with pytest.raises(ValueError, match="after the last completed session"):
        ai.plan(target="direction", algorithm="logistic", start=s[0], end=LAST + timedelta(1))
    with pytest.raises(ValueError, match="walk-forward validation needs at least 230"):
        ai.plan(target="direction", algorithm="logistic", start=s[-100], end=s[-1])
    with pytest.raises(ValueError, match="invalid parameters for gbm"):
        ai.plan(target="direction", algorithm="gbm", start=s[0], end=s[-1], params={"x": 1})
    with pytest.raises(ValueError, match="invalid ticker"):
        ai.plan(target="direction", algorithm="logistic", start=s[0], end=s[-1], symbols=["$$"])
    plan = ai.plan(target="volatility", algorithm="ridge", start=s[0], end=s[-1])
    assert plan.spec.horizon == 10 and plan.spec.name == "volatility-10d"
    assert plan.symbols == load_trading_config(DEFAULT_TRADING_CONFIG).config.universe.symbols
    assert plan.describe()["as_of"] == NOW.isoformat()


# -- training -------------------------------------------------------------------------------


def test_training_stores_a_validated_candidate(ai, ar_bars, db, calendar):
    m = train(ai, ar_bars)
    assert m["status"] == "candidate" and m["name"] == "direction-1d" and m["version"] == 1
    assert m["validation_passed"] is True, m["validation"]
    assert m["calibrated"] is True and m["calibration_method"] == "platt"
    assert m["output"] == "calibrated probability"
    assert m["data"]["synthetic_data"] is True and m["synthetic_data"] is True
    assert any("SYNTHETIC" in w for w in m["warnings"])
    assert m["data"]["symbols_with_data"] == SYMBOLS and len(m["data"]["fingerprint_sha256"]) == 64
    # Decisions stop at the requested end; the last label ends one session later.
    end_ts = calendar.daily_bar_timestamp(ar_bars[-2])
    assert m["data"]["dataset"]["last_decision"] == end_ts.isoformat()
    assert m["data"]["dataset"]["last_label_end"] == calendar.daily_bar_timestamp(LAST).isoformat()
    pooled = m["evaluation"]["pooled"]
    assert pooled["skill"] > 0 and pooled["model"]["n"] >= 300 and pooled["folds"] == 3
    assert m["evaluation"]["reliability"] and "oos" not in m["evaluation"]
    assert m["explain"]["permutation_importance"] and m["explain"]["standardized_coefficients"]
    assert m["final_fit"]["calibration_rows"] > 0
    assert [e["action"] for e in m["events"]] == ["trained"]
    assert audit_actions(db) == ["ai.model_trained"]
    # A second training run of the family is version 2.
    assert train(ai, ar_bars)["version"] == 2
    assert [x["version"] for x in ai.list_models(name="direction-1d")] == [2, 1]
    assert ai.list_models(status="production") == []
    with pytest.raises(ValueError, match="status must be one of"):
        ai.list_models(status="live")


def test_default_validation_refuses_synthetic_data(db, calendar, ar_bars):
    strict = service(db, calendar, config(validation={"min_oos_samples": 300}))
    m = train(strict, ar_bars)
    failed = [c["name"] for c in m["validation"]["checks"] if not c["passed"]]
    assert failed == ["real_data"] and m["validation_passed"] is False
    with pytest.raises(ModelRegistryError, match="failed validation \\(real_data\\)"):
        strict.approve(m["id"], "admin", "looks good")


def test_no_skill_cannot_be_approved(db, calendar, ai):
    start = start_for(calendar, LAST, 420)
    for i in range(6):
        store_frame(db, f"RW{i}", random_walk_frame(calendar, 420, seed=300 + i, start=start), NOW)
    m = train(ai, calendar.sessions(start, LAST), symbols=[f"RW{i}" for i in range(6)])
    assert m["validation_passed"] is False
    checks = {c["name"]: c["passed"] for c in m["validation"]["checks"]}
    assert checks["beats_baseline"] is False or checks["fold_consistency"] is False
    with pytest.raises(ModelRegistryError, match="failed validation"):
        ai.approve(m["id"], "admin", "ship it")


def test_training_without_data(ai, ar_bars):
    plan = ai.plan(
        target="direction", algorithm="logistic", start=ar_bars[0], end=ar_bars[-1], symbols=["ZZZ"]
    )
    with pytest.raises(ValueError, match="no stored bars"):
        ai.train(plan, "trader")


def test_fits_run_one_at_a_time_per_process(ai, ar_bars, monkeypatch):
    """Concurrent fits oversubscribe the cores (gradient boosting uses OpenMP), so
    trainings and comparisons in one process (API job threads) are serialized."""
    import threading

    import backend.ai.service as service_module

    active, peak, guard = [0], [0], threading.Lock()
    real = service_module.evaluate

    def counting(*args, **kwargs):
        with guard:
            active[0] += 1
            peak[0] = max(peak[0], active[0])
        try:
            return real(*args, **kwargs)
        finally:
            with guard:
                active[0] -= 1

    monkeypatch.setattr(service_module, "evaluate", counting)
    results, errors = [], []

    def run():
        try:
            results.append(train(ai, ar_bars, algorithm="logistic"))
        except Exception as exc:  # pragma: no cover - reported below
            errors.append(exc)

    threads = [threading.Thread(target=run) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=300)
    assert not errors and len(results) == 2
    assert peak[0] == 1
    assert sorted(m["version"] for m in results) == [1, 2]


# -- registry workflow ---------------------------------------------------------------------------


def test_full_promotion_workflow(ai, ar_bars, db):
    # Champion: default gradient boosting. Challenger: logistic regression, which
    # fits this (linear, injected) effect better out of sample.
    champ = train(ai, ar_bars, algorithm="gbm")
    with pytest.raises(ModelRegistryError, match="only approved models can be promoted"):
        ai.promote(champ["id"], "admin", "go")
    with pytest.raises(ValueError, match="reason is required"):
        ai.approve(champ["id"], "admin", "  ")
    approved = ai.approve(champ["id"], "admin", "validation reviewed")
    assert approved["status"] == "approved" and approved["approved_by"] == "admin"
    with pytest.raises(ModelRegistryError, match="only candidates can be approved"):
        ai.approve(champ["id"], "admin", "again")
    with pytest.raises(ModelRegistryError, match="no comparison against the baseline"):
        ai.promote(champ["id"], "admin", "go")
    first = ai.compare(champ["id"], "trader")
    assert first["champion_id"] is None and first["challenger_better"] is True
    assert first["details"]["rule"].startswith("no champion")
    prod = ai.promote(champ["id"], "admin", "first production model")
    assert prod["status"] == "production" and prod["replaces_id"] is None
    assert [p["id"] for p in ai.production()] == [champ["id"]]

    challenger = train(ai, ar_bars, algorithm="logistic")
    ai.approve(challenger["id"], "admin", "validation reviewed")
    # The comparison against the baseline does not count once there is a champion.
    with pytest.raises(ModelRegistryError, match=f"no comparison against champion {champ['id']}"):
        ai.promote(challenger["id"], "admin", "go")
    cmp = ai.compare(challenger["id"], "trader")
    assert cmp["champion_id"] == champ["id"] and cmp["challenger_better"] is True
    assert cmp["challenger_loss"] < cmp["champion_loss"] < cmp["baseline_loss"]
    assert cmp["improvement"] > 0.005 and cmp["folds"] == 3 and cmp["rows"] > 0
    assert cmp["details"]["champion"]["folds"] and cmp["details"]["notes"] == []
    new = ai.promote(challenger["id"], "admin", "beats the champion")
    assert new["status"] == "production" and new["replaces_id"] == champ["id"]
    old = ai.get_model(champ["id"])
    assert old["status"] == "retired" and "replaced by model" in old["retired_reason"]
    assert [p["id"] for p in ai.production()] == [challenger["id"]]

    # Rollback: a status change that restores the replaced champion.
    restored = ai.rollback("direction-1d", "admin", "unexpected live behaviour")
    assert restored["id"] == champ["id"] and restored["status"] == "production"
    assert ai.get_model(challenger["id"])["status"] == "retired"
    assert [e["action"] for e in restored["events"]] == [
        "trained",
        "approved",
        "compared",
        "promoted",
        "replaced",
        "restored",
    ]
    with pytest.raises(ModelRegistryError, match="replaced no earlier production model"):
        ai.rollback("direction-1d", "admin", "again")
    with pytest.raises(ModelRegistryError, match="has no production model"):
        ai.rollback("volatility-10d", "admin", "nothing there")

    retired = ai.retire(champ["id"], "admin", "switching the family off")
    assert retired["status"] == "retired" and ai.production() == []
    with pytest.raises(ModelRegistryError, match="already retired"):
        ai.retire(champ["id"], "admin", "again")
    with pytest.raises(LookupError, match="no production model"):
        ai.predict("AR0", name="direction-1d")
    assert audit_actions(db).count("ai.model_promoted") == 2
    assert "ai.model_rolled_back" in audit_actions(db)


def test_a_worse_or_equal_challenger_is_not_promoted(ai, ar_bars):
    champ = train(ai, ar_bars, algorithm="logistic")
    ai.approve(champ["id"], "admin", "ok")
    ai.compare(champ["id"], "trader")
    ai.promote(champ["id"], "admin", "first")
    for algorithm in ("gbm", "logistic"):  # worse; identical specification
        challenger = train(ai, ar_bars, algorithm=algorithm)
        ai.approve(challenger["id"], "admin", "ok")
        cmp = ai.compare(challenger["id"], "trader")
        assert cmp["challenger_better"] is False
        assert cmp["improvement"] <= 0
        with pytest.raises(ModelRegistryError, match="did not beat champion"):
            ai.promote(challenger["id"], "admin", "try anyway")
    assert [p["id"] for p in ai.production()] == [champ["id"]]


def test_comparisons_must_be_newer_than_the_champion(ai, ar_bars, db, calendar):
    a = train(ai, ar_bars, algorithm="gbm")
    b = train(ai, ar_bars, algorithm="logistic")
    for m in (a, b):
        ai.approve(m["id"], "admin", "ok")
    ai.compare(a["id"], "trader")
    ai.promote(a["id"], "admin", "first")
    ai.compare(b["id"], "trader")
    # The champion is re-promoted (rollback-style) after b's comparison was made.
    later = service(db, calendar, now=NOW + timedelta(hours=1))
    with db.session() as s:
        s.execute(
            update(MLModel).where(MLModel.id == a["id"]).values(promoted_at=later.clock.now())
        )
    with pytest.raises(ModelRegistryError, match="predates the current champion"):
        later.promote(b["id"], "admin", "go")


def test_compare_rejects_production_and_retired_models(ai, ar_bars):
    m = train(ai, ar_bars)
    ai.retire(m["id"], "admin", "not needed")
    with pytest.raises(ModelRegistryError, match="only candidates and approved"):
        ai.compare(m["id"], "trader")
    with pytest.raises(LookupError):
        ai.compare(999_999, "trader")
    with pytest.raises(LookupError):
        ai.approve(999_999, "admin", "x")
    assert ai.get_model(999_999) is None


# -- database guarantees ------------------------------------------------------------------------


def test_database_refuses_unvalidated_or_duplicate_production(ai, ar_bars, db):
    a = train(ai, ar_bars)
    b = train(ai, ar_bars)
    with pytest.raises(IntegrityError), db.session() as s:
        s.execute(update(MLModel).where(MLModel.id == a["id"]).values(status="approved"))
    with db.session() as s:
        s.execute(update(MLModel).where(MLModel.id == a["id"]).values(validation_passed=False))
    with pytest.raises(IntegrityError), db.session() as s:
        s.execute(
            update(MLModel)
            .where(MLModel.id == a["id"])
            .values(status="approved", approved_by="x", approved_at=NOW)
        )
    for m in (a, b):
        with db.session() as s:
            s.execute(
                update(MLModel)
                .where(MLModel.id == m["id"])
                .values(validation_passed=True, approved_by="x", approved_at=NOW)
            )
    with db.session() as s:
        s.execute(
            update(MLModel)
            .where(MLModel.id == a["id"])
            .values(status="production", promoted_by="x", promoted_at=NOW)
        )
    with pytest.raises(IntegrityError), db.session() as s:
        s.execute(
            update(MLModel)
            .where(MLModel.id == b["id"])
            .values(status="production", promoted_by="x", promoted_at=NOW)
        )


def test_tampered_or_foreign_artifacts_are_never_loaded(ai, ar_bars, db, calendar):
    m = train(ai, ar_bars)
    other_key = service(db, calendar, key=b"z" * 32)
    with pytest.raises(ModelArtifactError, match="signature does not verify"):
        other_key.approve(m["id"], "admin", "ok")
    with pytest.raises(ModelArtifactError, match="signature does not verify"):
        other_key.predict("AR0", model_id=m["id"])
    with db.session() as s:
        blob = s.scalar(select(MLModel.artifact).where(MLModel.id == m["id"]))
        s.execute(update(MLModel).where(MLModel.id == m["id"]).values(artifact=blob[:-1] + b"\x00"))
    fresh = service(db, calendar)  # no cached copy
    with pytest.raises(ModelArtifactError, match="signature does not verify"):
        fresh.approve(m["id"], "admin", "ok")
    assert ai.get_model(m["id"])["status"] == "candidate"


# -- predictions -----------------------------------------------------------------------------


def _production(ai, sessions, **kw):
    m = train(ai, sessions, **kw)
    ai.approve(m["id"], "admin", "ok")
    ai.compare(m["id"], "trader")
    return ai.promote(m["id"], "admin", "go")


def test_prediction_from_the_production_model(ai, ar_bars, calendar):
    m = _production(ai, ar_bars)
    p = ai.predict("ar0", name="direction-1d")
    assert p["symbol"] == "AR0" and p["model"]["id"] == m["id"]
    assert 0 < p["probability"] < 1 and p["probability"] == p["score"]
    assert p["calibrated"] is True and p["output"] == "calibrated probability"
    assert p["bar_ts"] == calendar.daily_bar_timestamp(LAST) and p["stale"] is False
    assert p["meaning"] == "probability that the close 1 session ahead is above the next open"
    assert "not a recommendation" in p["disclaimer"]
    assert "next 1 sessions" not in p["meaning"] and "not a recommendation" in p["disclaimer"]
    assert any("SYNTHETIC" in w for w in p["warnings"])
    assert len(p["explanation"]["top"]) == 5 and "linear" in p["explanation"]["method"]
    assert len(p["features"]) == 20 and m["feature_set"] == "tech-v1"
    assert p["features"]["ret_1"]["description"]

    # Point in time: an earlier as_of uses the bar available then.
    earlier = ai.predict("AR0", name="direction-1d", as_of=NOW - timedelta(days=1))
    assert earlier["bar_ts"] == calendar.daily_bar_timestamp(date(2024, 7, 9))
    assert earlier["stale"] is False
    # A later clock with no new bars: still predicts, flagged stale.
    late = ai.predict("AR0", name="direction-1d", as_of=NOW + timedelta(days=3))
    assert late["stale"] is True and any("stale" in w for w in late["warnings"])

    with pytest.raises(ValueError, match="not enough stored bars"):
        ai.predict("AR0", name="direction-1d", as_of=NOW - timedelta(days=600))
    with pytest.raises(ValueError, match="give a model family"):
        ai.predict("AR0")
    with pytest.raises(ValueError, match="timezone-aware"):
        ai.predict("AR0", name="direction-1d", as_of=datetime(2024, 7, 10))


def test_candidate_and_uncalibrated_predictions_are_labelled(ai, ar_bars):
    m = train(ai, ar_bars, calibration="none")
    assert m["calibrated"] is False and m["validation_passed"] is False
    assert m["output"] == "UNCALIBRATED score: not a probability"
    p = ai.predict("AR1", model_id=m["id"])
    assert p["probability"] is None and 0 < p["score"] < 1
    assert p["calibrated"] is False and p["output"].startswith("UNCALIBRATED")
    assert any("not approved for use" in w for w in p["warnings"])


def test_regression_prediction_has_an_interval(ai, db, calendar, ar_bars):
    plan = ai.plan(
        target="volatility",
        horizon=5,
        algorithm="ridge",
        start=ar_bars[0],
        end=ar_bars[-6],
        symbols=SYMBOLS,
    )
    m = ai.train(plan, "trader").model
    assert m["kind"] == "regression" and m["calibrated"] is False
    assert "residual_quantiles" in m["evaluation"]
    p = ai.predict("AR2", model_id=m["id"])
    low, high = p["interval_80"]
    assert 0 < low < p["value"] < high < 1  # daily volatility, not log
    assert p["calibrated"] is None and "probability" not in p
    assert "permutation" not in p["explanation"]["method"]  # ridge: linear contributions


def test_gbm_predictions_explain_with_global_importance(ai, ar_bars):
    m = train(ai, ar_bars, algorithm="gbm", params={"max_iter": 30})
    p = ai.predict("AR3", model_id=m["id"])
    assert "permutation importance" in p["explanation"]["method"]
    assert p["explanation"]["top"] and "importance" in p["explanation"]["top"][0]
