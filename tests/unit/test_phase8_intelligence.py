"""Phase 8: XGBoost models, new targets, multi-horizon forecasts, market regimes.

SYNTHETIC DATA ONLY. AR(1) series carry an injected, known effect so the pipeline
can be checked for finding it; random walks carry none. Nothing here says
anything about real markets.
"""

from __future__ import annotations

import math
from datetime import date

import numpy as np
import pandas as pd
import pytest

from backend.ai import artifacts
from backend.ai.estimators import XGBClassifierModel, build_estimator, validate_params
from backend.ai.features import FeatureStore
from backend.ai.forecast import HorizonForecast, best_horizon, combine
from backend.ai.labels import ADVERSE_ATR_MULT, TARGETS, Target, make_labels
from backend.ai.training import TrainingSpec, build_dataset, evaluate, fit_final, validate
from backend.core.calendar import TradingCalendar
from backend.core.config import (
    AICalibrationConfig,
    AIValidationConfig,
    AIWalkForwardConfig,
    RegimePolicyConfig,
)
from backend.core.errors import ModelArtifactError
from backend.regime.engine import (
    Regime,
    RegimeInputs,
    classify,
    policy_for,
    regime_series,
)
from backend.regime.engine import (
    evaluate as regime_evaluate,
)
from tests.fixtures import ar1_frame, frame_from_ohlc, random_walk_frame

CAL = TradingCalendar()
WF = AIWalkForwardConfig(n_splits=4, min_train_sessions=250, test_sessions=60, embargo_sessions=2)
CALIB = AICalibrationConfig()
VALID_SYNTH = AIValidationConfig(min_oos_samples=500, allow_synthetic_data=True)
XGB_FAST = {"n_estimators": 60, "max_depth": 2, "min_child_weight": 20.0}


def _dataset(maker, target=Target.DIRECTION, horizon=1, symbols=6, **kw):
    frames = {f"S{i}": maker(CAL, 700, seed=100 + i, **kw) for i in range(symbols)}
    store = FeatureStore(frames, "tech-v1")
    as_of = max(f["available_at"].iloc[-1] for f in frames.values())
    return build_dataset(store, target, horizon, as_of=as_of)


@pytest.fixture(scope="module")
def ar_data():
    return _dataset(ar1_frame, phi=-0.3)


# -- XGBoost ------------------------------------------------------------------------------


def test_xgboost_params_are_validated():
    assert validate_params("classification", "xgboost", None)["max_depth"] == 3
    with pytest.raises(ValueError, match="max_depth"):
        validate_params("classification", "xgboost", {"max_depth": 50})
    with pytest.raises(ValueError, match=r"unknown|Extra"):
        validate_params("regression", "xgboost", {"booster": "dart"})


def test_xgboost_finds_an_injected_effect_and_passes_the_gate(ar_data):
    spec = TrainingSpec(
        Target.DIRECTION, 1, "xgboost", "tech-v1", params=XGB_FAST, calibration="platt"
    )
    report = evaluate(ar_data, spec, WF, CALIB, importance=False)
    pooled = report["pooled"]
    assert pooled["skill"] > 0.005 and pooled["fold_win_rate"] >= 0.75
    assert 0.55 < pooled["model"]["auc"] < 0.75
    assert pooled["model"]["ece"] < 0.05
    assert validate(report, spec, synthetic=True, cfg=VALID_SYNTH)["passed"] is True
    # Synthetic data is never eligible without the explicit test override.
    strict = AIValidationConfig(min_oos_samples=500)
    failed = {
        c["name"]
        for c in validate(report, spec, synthetic=True, cfg=strict)["checks"]
        if not c["passed"]
    }
    assert failed == {"real_data"}


def test_xgboost_finds_no_skill_in_a_random_walk():
    rw = _dataset(random_walk_frame)
    spec = TrainingSpec(
        Target.DIRECTION, 1, "xgboost", "tech-v1", params=XGB_FAST, calibration="platt"
    )
    report = evaluate(rw, spec, WF, CALIB, importance=False)
    assert report["pooled"]["skill"] < 0.01
    assert not validate(report, spec, synthetic=True, cfg=VALID_SYNTH)["passed"]


def test_xgboost_is_deterministic_and_explains_rows(ar_data):
    X, y = ar_data.X(), ar_data.y()
    a = build_estimator("classification", "xgboost", XGB_FAST, 7, "direction").fit(X, y)
    b = build_estimator("classification", "xgboost", XGB_FAST, 7, "direction").fit(X, y)
    assert isinstance(a, XGBClassifierModel)
    np.testing.assert_array_equal(a.predict(X.iloc[:50]), b.predict(X.iloc[:50]))
    contrib = a.contributions(X.iloc[:5])
    assert set(contrib) == set(X.columns)
    assert all(math.isfinite(v) for v in contrib.values())


def test_xgboost_regressor_and_signed_artifact_roundtrip(ar_data):
    ds = _dataset(ar1_frame, target=Target.FORWARD_RETURN, horizon=2, phi=-0.3)
    spec = TrainingSpec(Target.FORWARD_RETURN, 2, "xgboost", "tech-v1", params=XGB_FAST)
    model, _ = fit_final(ds, spec, CALIB, embargo=2)
    assert model.library_versions["xgboost"]
    key = b"k" * 32
    blob, sha, sig = artifacts.dump(model, key)
    loaded = artifacts.load(blob, sha, sig, key)
    X = ds.X().iloc[:10]
    np.testing.assert_allclose(loaded.predict(X)["value"], model.predict(X)["value"])
    # A model written by another xgboost minor version is refused.
    model.library_versions["xgboost"] = "0.1.0"
    blob, sha, sig = artifacts.dump(model, key)
    with pytest.raises(ModelArtifactError, match="xgboost"):
        artifacts.load(blob, sha, sig, key)


# -- labels -------------------------------------------------------------------------------


def test_forward_return_label_is_the_next_open_to_close_log_return():
    rows = [(100, 101, 99, 100), (102, 104, 101, 103), (103, 106, 102, 105), (105, 107, 104, 106)]
    f = frame_from_ohlc(rows, CAL, start=date(2024, 1, 2))
    lab = make_labels(f, Target.FORWARD_RETURN, 2)
    assert lab["y"].iloc[0] == pytest.approx(math.log(105 / 102))
    assert lab["y"].iloc[1] == pytest.approx(math.log(106 / 103))
    assert lab["y"].iloc[2:].isna().all()
    assert lab["label_end"].iloc[0] == f.index[2]


def test_adverse_move_label_uses_atr_known_at_decision_time():
    # 20 quiet bars (true range 2), then entry at 100: a low of 97 is exactly 1.5 ATR.
    quiet = [(100, 101, 99, 100)] * 20
    for low, expected in ((97.0, 1.0), (97.01, 0.0)):
        rows = [*quiet, (100, 101, 99.5, 100), (100, 101, low, 100), (100, 101, 99.5, 100)]
        f = frame_from_ohlc(rows, CAL, start=date(2024, 1, 2))
        lab = make_labels(f, Target.ADVERSE_MOVE, 2)
        assert ADVERSE_ATR_MULT == 1.5
        # Decision at row 19 (last quiet bar): window rows 20..21, entry open[20] = 100.
        assert lab["y"].iloc[19] == expected
    assert TARGETS[Target.ADVERSE_MOVE].kind == "classification"
    assert TARGETS[Target.FORWARD_RETURN].kind == "regression"


@pytest.mark.parametrize("target", [Target.FORWARD_RETURN, Target.ADVERSE_MOVE])
def test_new_labels_never_change_when_later_bars_are_appended(target):
    full = random_walk_frame(CAL, 300, seed=3)
    short = full.iloc[:250]
    a = make_labels(short, target, 5)["y"]
    b = make_labels(full, target, 5)["y"].iloc[:250]
    known = a.notna()
    pd.testing.assert_series_equal(a[known], b[known])


# -- forecast combiner ---------------------------------------------------------------------


def _pred(**kw):
    base = {"model": {"id": 1}, "warnings": [], "stale": False}
    return {**base, **kw}


def test_combine_reports_calibrated_quantities_only():
    f = combine(
        5,
        {
            "direction": _pred(probability=0.58, score=0.58),
            "forward_return": _pred(value=math.log(1.02), interval_80=[-0.03, 0.05]),
            "volatility": _pred(value=0.02),
            "adverse_move": _pred(probability=None, score=0.3),
        },
    )
    assert f.probability_up == pytest.approx(0.58)
    assert f.expected_return == pytest.approx(0.02)
    assert f.expected_volatility == pytest.approx(0.02 * math.sqrt(5))
    assert f.risk_adjusted_return == pytest.approx(0.02 / (0.02 * math.sqrt(5)))
    # Uncalibrated adverse-move score is never presented as a probability.
    assert f.probability_adverse is None and f.probability_adverse_score == pytest.approx(0.3)
    assert any("uncalibrated" in w for w in f.warnings)
    assert f.complete


def test_missing_and_stale_models_are_never_filled_in():
    f = combine(
        2,
        {
            "direction": None,
            "forward_return": _pred(value=0.01, stale=True),
            "volatility": _pred(value=0.015),
            "adverse_move": None,
        },
    )
    assert f.probability_up is None and f.expected_return is None
    assert f.risk_adjusted_return is None
    assert set(f.missing) == {"direction", "forward_return", "adverse_move"}
    assert not f.complete


def test_best_horizon_requires_calibrated_positive_edge():
    good = HorizonForecast(
        5,
        probability_up=0.56,
        expected_return=0.01,
        expected_volatility=0.04,
        risk_adjusted_return=0.25,
    )
    better = HorizonForecast(
        10,
        probability_up=0.55,
        expected_return=0.03,
        expected_volatility=0.06,
        risk_adjusted_return=0.5,
        probability_adverse=0.4,
    )
    risky = HorizonForecast(
        2,
        probability_up=0.6,
        expected_return=0.02,
        expected_volatility=0.02,
        risk_adjusted_return=1.0,
        probability_adverse=0.7,
    )
    uncal = HorizonForecast(
        3,
        probability_up_score=0.9,
        expected_return=0.05,
        expected_volatility=0.02,
        risk_adjusted_return=2.5,
    )
    assert best_horizon([good, better, risky, uncal]).horizon == 10
    assert best_horizon([uncal]) is None
    assert best_horizon([]) is None


# -- market regime -------------------------------------------------------------------------


def _series(returns: np.ndarray, start=100.0) -> pd.Series:
    idx = pd.bdate_range("2020-01-01", periods=len(returns))
    return pd.Series(start * np.exp(np.cumsum(returns)), index=idx)


def _inputs(drift: float, vol: float, n: int = 400, seed: int = 0) -> RegimeInputs:
    rng = np.random.default_rng(seed)

    def path(k):
        return _series(rng.normal(drift, vol, n) + 0 * k)

    return RegimeInputs(
        indexes={"SPY": path(0), "QQQ": path(1), "IWM": path(2)},
        universe={f"U{i}": path(i) for i in range(20)},
        sectors={f"X{i}": path(i) for i in range(6)},
    )


@pytest.mark.parametrize(
    ("score", "regime"),
    [
        (0.5, Regime.STRONG_BULLISH),
        (0.49, Regime.MODERATE_BULLISH),
        (0.15, Regime.MODERATE_BULLISH),
        (0.14, Regime.NEUTRAL),
        (-0.14, Regime.NEUTRAL),
        (-0.15, Regime.MODERATE_BEARISH),
        (-0.49, Regime.MODERATE_BEARISH),
        (-0.5, Regime.STRONG_BEARISH),
        (float("nan"), Regime.UNKNOWN),
    ],
)
def test_classification_thresholds(score, regime):
    assert classify(score) is regime


def test_steady_uptrend_with_low_volatility_is_strong_bullish():
    r = regime_evaluate(_inputs(0.002, 0.004))
    assert r.regime is Regime.STRONG_BULLISH and r.score > 0.5
    assert all(v is not None for v in r.components.values())


def test_volatile_downtrend_is_strong_bearish():
    r = regime_evaluate(_inputs(-0.004, 0.03))
    assert r.regime is Regime.STRONG_BEARISH and r.score <= -0.5


def test_short_or_missing_primary_index_is_unknown():
    short = _inputs(0.001, 0.01, n=150)
    assert regime_evaluate(short).regime is Regime.UNKNOWN
    missing = RegimeInputs(indexes={"QQQ": _inputs(0.001, 0.01).indexes["QQQ"]})
    r = regime_evaluate(missing)
    assert r.regime is Regime.UNKNOWN and "SPY" in r.reasons[0]


def test_regime_uses_only_data_up_to_each_date():
    inputs = _inputs(0.001, 0.01, n=400)
    dates = list(inputs.indexes["SPY"].index[[250, 300, 399]])
    full = regime_series(inputs, dates)
    # Changing the data after a date does not change that date's regime.
    altered = RegimeInputs(
        indexes={k: v.where(v.index <= dates[0], v * 0.5) for k, v in inputs.indexes.items()},
        universe=inputs.universe,
        sectors=inputs.sectors,
    )
    assert regime_series(altered, dates[:1])[dates[0]].score == pytest.approx(full[dates[0]].score)


def test_policy_blocks_entries_for_unknown_and_strong_bearish_and_only_tightens():
    policy = RegimePolicyConfig()
    assert not policy_for(Regime.UNKNOWN, policy).allow_new_entries
    bear = policy_for(Regime.STRONG_BEARISH, policy)
    assert not bear.allow_new_entries and bear.exposure_multiplier == 0 and bear.exit_positions
    assert policy_for(Regime.NEUTRAL, policy).exposure_multiplier == 0.75
    with pytest.raises(ValueError):
        RegimePolicyConfig(rules={**policy.rules, "unknown": {"allow_new_entries": True}})
    with pytest.raises(ValueError):
        RegimePolicyConfig(rules={"neutral": {"exposure_multiplier": 1.5}})
