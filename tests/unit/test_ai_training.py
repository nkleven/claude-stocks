"""Metrics, calibration, walk-forward training and the validation gate.

SYNTHETIC DATA ONLY. Random walks have no predictable component, so a correct
pipeline must find no skill in them; AR(1) data has a known, injected one, so a
correct pipeline must find it. Neither says anything about real markets.
"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest
from sklearn.metrics import brier_score_loss
from sklearn.metrics import log_loss as sk_log_loss

from backend.ai.estimators import validate_params
from backend.ai.features import FeatureStore
from backend.ai.labels import Target
from backend.ai.metrics import (
    IsotonicCalibrator,
    PlattCalibrator,
    brier,
    choose_calibrator,
    classification_metrics,
    expected_calibration_error,
    log_loss,
    regression_metrics,
    reliability,
    skill,
)
from backend.ai.training import (
    Dataset,
    TrainingSpec,
    build_dataset,
    evaluate,
    fit_final,
    validate,
)
from backend.core.config import (
    AICalibrationConfig,
    AIValidationConfig,
    AIWalkForwardConfig,
)
from tests.fixtures import ar1_frame, random_walk_frame

WF = AIWalkForwardConfig(n_splits=4, min_train_sessions=250, test_sessions=60, embargo_sessions=2)
CAL = AICalibrationConfig()
VALID = AIValidationConfig(min_oos_samples=500)
VALID_SYNTH = AIValidationConfig(min_oos_samples=500, allow_synthetic_data=True)


# -- metrics ------------------------------------------------------------------------------


def test_metrics_match_reference_implementations():
    rng = np.random.default_rng(0)
    p = rng.uniform(0.05, 0.95, 2000)
    y = (rng.uniform(size=2000) < p).astype(float)
    assert log_loss(y, p) == pytest.approx(sk_log_loss(y, p))
    assert brier(y, p) == pytest.approx(brier_score_loss(y, p))
    # Outcomes drawn from the stated probabilities: well calibrated.
    assert expected_calibration_error(y, p) < 0.04
    table = reliability(y, p, bins=10)
    assert sum(r["count"] for r in table) == 2000
    assert all(abs(r["mean_predicted"] - r["observed_rate"]) < 0.08 for r in table)
    m = classification_metrics(y, p)
    assert 0.6 < m["auc"] < 0.9 and m["n"] == 2000
    assert skill(0.9, 1.0) == pytest.approx(0.1) and np.isnan(skill(1.0, 0.0))


def test_single_class_metrics_have_no_auc():
    m = classification_metrics(np.ones(10), np.full(10, 0.7))
    assert m["auc"] is None and m["base_rate"] == 1.0


def test_regression_metrics():
    y = np.array([1.0, 2.0, 3.0, 4.0])
    m = regression_metrics(y, y + 0.5)
    assert m["mse"] == pytest.approx(0.25) and m["mae"] == pytest.approx(0.5)
    assert m["ic"] == pytest.approx(1.0)
    assert regression_metrics(y, np.zeros(4))["ic"] is None  # constant prediction


@pytest.mark.parametrize("calibrator", [PlattCalibrator, IsotonicCalibrator])
def test_calibration_repairs_distorted_probabilities(calibrator):
    rng = np.random.default_rng(1)
    true_p = rng.uniform(0.1, 0.9, 6000)
    y = (rng.uniform(size=6000) < true_p).astype(float)
    distorted = true_p**3  # systematically too low
    fit, test = slice(0, 3000), slice(3000, None)
    cal = calibrator().fit(distorted[fit], y[fit])
    before = expected_calibration_error(y[test], distorted[test])
    after = expected_calibration_error(y[test], cal.transform(distorted[test]))
    assert before > 0.15 and after < 0.04
    assert log_loss(y[test], cal.transform(distorted[test])) < log_loss(y[test], distorted[test])


def test_platt_on_one_class_is_constant():
    cal = PlattCalibrator().fit(np.array([0.2, 0.4]), np.array([1.0, 1.0]))
    assert (cal.transform(np.array([0.1, 0.9])) == 1.0).all()


def test_choose_calibrator():
    assert choose_calibrator("none", 10_000, 1000) is None
    assert isinstance(choose_calibrator("auto", 999, 1000), PlattCalibrator)
    assert isinstance(choose_calibrator("auto", 1000, 1000), IsotonicCalibrator)
    assert isinstance(choose_calibrator("isotonic", 10, 1000), IsotonicCalibrator)
    with pytest.raises(ValueError):
        choose_calibrator("magic", 10, 10)


# -- specs ----------------------------------------------------------------------------------


def test_spec_validation():
    spec = TrainingSpec(Target.DIRECTION, 5, "gbm", "tech-v1", {"max_depth": 2})
    assert spec.name == "direction-5d" and spec.kind == "classification"
    assert spec.params["max_depth"] == 2 and spec.params["max_iter"] == 200
    assert TrainingSpec.from_dict(spec.describe()) == spec
    with pytest.raises(ValueError, match="not available for regression"):
        TrainingSpec(Target.VOLATILITY, 10, "logistic", "tech-v1")
    with pytest.raises(ValueError, match="invalid parameters for gbm"):
        TrainingSpec(Target.DIRECTION, 5, "gbm", "tech-v1", {"max_depth": 50})
    with pytest.raises(ValueError, match="invalid parameters for logistic"):
        TrainingSpec(Target.DIRECTION, 5, "logistic", "tech-v1", {"penalty": "none"})
    with pytest.raises(ValueError, match="calibration must be one of"):
        TrainingSpec(Target.DIRECTION, 5, "logistic", "tech-v1", calibration="magic")
    with pytest.raises(ValueError, match="unknown feature set"):
        TrainingSpec(Target.DIRECTION, 5, "logistic", "tech-v2")
    assert validate_params("regression", "baseline", None) == {}
    # Regression targets have no probability to calibrate.
    reg = TrainingSpec(Target.MOMENTUM, 20, "ridge", "tech-v1", calibration="isotonic")
    assert not reg.calibrates and reg.describe()["calibration"] is None


# -- training on synthetic data -------------------------------------------------------------


def _dataset(calendar, maker, target=Target.DIRECTION, horizon=1, symbols=6, **kw) -> Dataset:
    frames = {f"S{i}": maker(calendar, 700, seed=100 + i, **kw) for i in range(symbols)}
    store = FeatureStore(frames, "tech-v1")
    as_of = max(f["available_at"].iloc[-1] for f in frames.values())
    return build_dataset(store, target, horizon, as_of=as_of)


@pytest.fixture(scope="module")
def ar_data():
    from backend.core.calendar import TradingCalendar

    return _dataset(TradingCalendar(), ar1_frame, phi=-0.3)


@pytest.fixture(scope="module")
def rw_data():
    from backend.core.calendar import TradingCalendar

    return _dataset(TradingCalendar(), random_walk_frame)


def test_dataset_shape(ar_data):
    f = ar_data.frame
    assert list(f.columns[:6]) == [
        "symbol",
        "ts",
        "available_at",
        "label_end",
        "label_available_at",
        "y",
    ]
    assert f[list(ar_data.features)].notna().all().all() and f["y"].isin([0, 1]).all()
    assert (f["label_end"] > f["ts"]).all()
    assert f["ts"].is_monotonic_increasing
    info = ar_data.describe()
    assert info["symbols"] == 6 and info["rows"] == len(f)


def test_finds_an_injected_effect(ar_data):
    """AR(1) returns with phi = -0.3: the next move is partly predictable from the
    last return. Logistic regression must beat the base rate out of sample, with
    calibrated, plausible probabilities."""
    spec = TrainingSpec(Target.DIRECTION, 1, "logistic", "tech-v1", calibration="platt")
    report = evaluate(ar_data, spec, WF, CAL)
    pooled = report["pooled"]
    assert pooled["skill"] > 0.01 and pooled["fold_win_rate"] == 1.0
    assert 0.55 < pooled["model"]["auc"] < 0.75
    assert pooled["model"]["ece"] < 0.05
    assert report["permutation_importance"]  # out-of-sample, last fold
    top = next(iter(report["permutation_importance"]))
    assert top in {"ret_1", "gap", "close_location", "rsi_14"}
    for fold in report["folds"]:
        assert fold["calibrator"] == "platt" and fold["uncalibrated"]["n"] == fold["test_rows"]
        assert fold["purged_rows"] > 0
    assert sum(r["count"] for r in report["reliability"]) == pooled["model"]["n"]

    result = validate(report, spec, synthetic=True, cfg=VALID)
    failed = {c["name"] for c in result["checks"] if not c["passed"]}
    assert failed == {"real_data"}  # synthetic data is never eligible by default
    assert validate(report, spec, synthetic=True, cfg=VALID_SYNTH)["passed"] is True
    assert validate(report, spec, synthetic=False, cfg=VALID)["passed"] is True


def test_no_skill_on_a_random_walk(rw_data):
    spec = TrainingSpec(Target.DIRECTION, 1, "logistic", "tech-v1", calibration="platt")
    report = evaluate(rw_data, spec, WF, CAL, importance=False)
    assert abs(report["pooled"]["skill"]) < 0.01
    assert report["pooled"]["model"]["auc"] < 0.55
    result = validate(report, spec, synthetic=False, cfg=VALID)
    assert result["passed"] is False
    assert {c["name"]: c["passed"] for c in result["checks"]}["beats_baseline"] is False


def test_shuffled_labels_destroy_the_effect(ar_data):
    """Leakage test: with labels shuffled the features carry no information, so any
    remaining 'skill' would have to come from leakage in the pipeline."""
    rng = np.random.default_rng(5)
    frame = ar_data.frame.copy()
    frame["y"] = rng.permutation(frame["y"].to_numpy())
    shuffled = Dataset(frame, ar_data.features)
    spec = TrainingSpec(Target.DIRECTION, 1, "logistic", "tech-v1", calibration="platt")
    report = evaluate(shuffled, spec, WF, CAL, importance=False)
    assert report["pooled"]["skill"] < 0.005
    assert report["pooled"]["model"]["auc"] < 0.53
    assert validate(report, spec, synthetic=False, cfg=VALID)["passed"] is False


def test_timestamp_shifted_features_are_flagged_as_leakage(ar_data):
    """Leakage test: features taken one session later (t+1 instead of t) contain the
    label's own move. The resulting implausible AUC must fail validation."""
    frame = ar_data.frame.copy()
    names = list(ar_data.features)
    frame[names] = frame.groupby("symbol")[names].shift(-1)
    frame = frame.dropna(subset=names).reset_index(drop=True)
    leaky = Dataset(frame, ar_data.features)
    spec = TrainingSpec(Target.DIRECTION, 1, "logistic", "tech-v1", calibration="platt")
    report = evaluate(leaky, spec, WF, CAL, importance=False)
    assert report["pooled"]["model"]["auc"] > 0.9
    result = validate(report, spec, synthetic=False, cfg=VALID)
    checks = {c["name"]: c for c in result["checks"]}
    assert checks["plausibility"]["passed"] is False and result["passed"] is False


def test_gbm_with_isotonic_calibration(calendar):
    """Isotonic calibration needs a large holdout (here about 1,000-1,400 rows per
    fold); on a few hundred it overfits, which is why ``auto`` picks Platt then."""
    ds = _dataset(calendar, ar1_frame, phi=-0.3, symbols=12)
    spec = TrainingSpec(
        Target.DIRECTION, 1, "gbm", "tech-v1", {"max_iter": 60}, calibration="isotonic"
    )
    report = evaluate(ds, spec, WF, CAL, importance=False)
    assert report["pooled"]["skill"] > 0.01 and report["folds"][0]["calibrator"] == "isotonic"
    assert all(f["calibration_rows"] > 900 for f in report["folds"])
    assert "reliability_uncalibrated" in report
    predictions = report["oos"]["prediction"]
    assert predictions.min() >= 0.01 and predictions.max() <= 0.99  # bounded
    again = evaluate(ds, spec, WF, CAL, importance=False)
    np.testing.assert_array_equal(predictions, again["oos"]["prediction"])


def test_uncalibrated_models_are_labelled_and_not_eligible(ar_data):
    spec = TrainingSpec(Target.DIRECTION, 1, "logistic", "tech-v1", calibration="none")
    report = evaluate(ar_data, spec, WF, CAL, importance=False)
    assert "uncalibrated" not in report["pooled"] and report["folds"][0]["calibrator"] is None
    checks = {c["name"]: c for c in validate(report, spec, synthetic=False, cfg=VALID)["checks"]}
    assert checks["calibrated"]["passed"] is False
    assert "uncalibrated" in checks["calibrated"]["detail"]
    model, info = fit_final(ar_data, spec, CAL, embargo=2)
    assert model.calibrated is False and model.calibration_method is None
    assert info["calibration_rows"] == 0 and info["fit_rows"] == len(ar_data)


def test_baselines_are_not_candidates(ar_data):
    spec = TrainingSpec(Target.DIRECTION, 1, "baseline", "tech-v1", calibration="platt")
    report = evaluate(ar_data, spec, WF, CAL)
    assert report["pooled"]["skill"] == pytest.approx(0.0, abs=0.01)
    assert "permutation_importance" not in report
    checks = {c["name"]: c for c in validate(report, spec, synthetic=False, cfg=VALID)["checks"]}
    assert checks["candidate_model"]["passed"] is False


def test_final_model_predicts_calibrated_probabilities(ar_data):
    spec = TrainingSpec(Target.DIRECTION, 1, "logistic", "tech-v1", calibration="auto")
    model, info = fit_final(ar_data, spec, CAL, embargo=2)
    # Fewer holdout rows than isotonic_min_samples: Platt scaling.
    assert model.calibrated and model.calibration_method == "platt"
    assert 0 < info["calibration_rows"] < CAL.isotonic_min_samples
    assert info["holdout_uncalibrated"]["n"] == info["calibration_rows"]
    lower = AICalibrationConfig(isotonic_min_samples=100)
    assert fit_final(ar_data, spec, lower, embargo=2)[0].calibration_method == "isotonic"
    assert info["fit_rows"] + info["calibration_rows"] < len(ar_data)  # purged in between
    out = model.predict(ar_data.X().iloc[-50:])
    assert ((out["value"] > 0) & (out["value"] < 1)).all() and len(out["raw"]) == 50
    assert model.library_versions["scikit-learn"]
    contrib = model.estimator.contributions(ar_data.X().iloc[-1:])
    assert set(contrib) == set(ar_data.features)


def test_regression_targets(calendar):
    vol = _dataset(calendar, ar1_frame, target=Target.VOLATILITY, horizon=10, symbols=4, phi=0.0)
    spec = TrainingSpec(Target.VOLATILITY, 10, "ridge", "tech-v1")
    report = evaluate(vol, spec, WF, CAL, importance=False)
    assert report["pooled"]["primary_metric"] == "mse"
    assert "reliability" not in report and set(report["residual_quantiles"]) >= {"q10", "q90"}
    checks = {c["name"] for c in validate(report, spec, synthetic=False, cfg=VALID)["checks"]}
    assert "calibrated" not in checks and "plausibility" not in checks
    model, _ = fit_final(vol, spec, CAL, 2, residuals=report["residual_quantiles"])
    out = model.predict(vol.X().iloc[-5:])
    assert (out["q10"] < out["value"]).all() and (out["value"] < out["q90"]).all()

    mom = _dataset(calendar, random_walk_frame, target=Target.MOMENTUM, horizon=20, symbols=4)
    gbm = TrainingSpec(Target.MOMENTUM, 20, "gbm", "tech-v1", {"max_iter": 30})
    report = evaluate(mom, gbm, WF, CAL)
    assert report["pooled"]["skill"] < 0.02  # nothing to find in a random walk
    assert report["permutation_importance"]


def test_empty_dataset(calendar):
    empty = Dataset(pd.DataFrame(columns=["y"]), ("ret_1",))
    spec = TrainingSpec(Target.DIRECTION, 1, "logistic", "tech-v1")
    with pytest.raises(ValueError, match="empty"):
        evaluate(empty, spec, WF, CAL)
    with pytest.raises(ValueError, match="empty"):
        fit_final(empty, spec, CAL, 0)


def test_artifacts_are_loaded_only_when_signed_intact_and_compatible(ar_data):
    """Pickle can run code on load: nothing is unpickled unless the signature verifies;
    a wrong checksum, a foreign object or another scikit-learn version is refused."""
    import dataclasses
    import hashlib
    import pickle

    from backend.ai import artifacts
    from backend.core.errors import ModelArtifactError

    key, other = b"k" * 32, b"o" * 32
    spec = TrainingSpec(Target.DIRECTION, 1, "logistic", "tech-v1", calibration="platt")
    model, _ = fit_final(ar_data, spec, CAL, embargo=2)
    blob, sha, sig = artifacts.dump(model, key)
    assert artifacts.load(blob, sha, sig, key).features == model.features
    with pytest.raises(ModelArtifactError, match="signature does not verify"):
        artifacts.load(blob, sha, sig, other)
    with pytest.raises(ModelArtifactError, match="signature does not verify"):
        artifacts.load(blob[:-1] + b"\x00", sha, sig, key)
    with pytest.raises(ModelArtifactError, match="checksum does not match"):
        artifacts.load(blob, "0" * 64, sig, key)

    def signed(obj):
        raw = pickle.dumps(obj)
        return raw, hashlib.sha256(raw).hexdigest(), artifacts.signature(raw, key)

    with pytest.raises(ModelArtifactError, match="does not contain a trained model"):
        artifacts.load(*signed({"not": "a model"}), key)
    old = dataclasses.replace(model, library_versions={"scikit-learn": "0.24.2"})
    with pytest.raises(ModelArtifactError, match=r"trained with scikit-learn 0\.24\.2"):
        artifacts.load(*signed(old), key)
