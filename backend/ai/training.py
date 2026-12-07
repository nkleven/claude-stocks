"""Datasets, walk-forward evaluation, final fitting and validation.

Pure computation on data handed in: no database access. ``AIService`` loads the
point-in-time bars, calls these functions and stores the results.

Walk-forward evaluation (per fold): fit on the purged training window minus a
calibration holdout, calibrate on that holdout, predict the test block. The
baseline is fitted on the same training window. All reported metrics are out of
sample. The final model is fitted the same way on all rows.
"""

from __future__ import annotations

import platform
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import numpy as np
import pandas as pd
import sklearn

from backend.ai.estimators import Estimator, build_estimator, validate_params
from backend.ai.features import FeatureStore, feature_names
from backend.ai.labels import TARGETS, Target, check_horizon, make_labels
from backend.ai.metrics import (
    PRIMARY_METRIC,
    choose_calibrator,
    classification_metrics,
    regression_metrics,
    reliability,
    residual_quantiles,
    skill,
)
from backend.ai.splits import Fold, Positions, calibration_split, walk_forward_folds
from backend.core.config import AICalibrationConfig, AIValidationConfig, AIWalkForwardConfig

CALIBRATION_METHODS = ("auto", "isotonic", "platt", "none")
META_COLUMNS = ("symbol", "ts", "available_at", "label_end", "label_available_at", "y")


@dataclass(frozen=True)
class TrainingSpec:
    target: Target
    horizon: int
    algorithm: str
    feature_set: str
    params: dict[str, Any] = field(default_factory=dict)
    calibration: str = "auto"
    seed: int = 7

    def __post_init__(self) -> None:
        check_horizon(self.target, self.horizon)
        feature_names(self.feature_set)
        if self.calibration not in CALIBRATION_METHODS:
            raise ValueError(
                f"calibration must be one of {', '.join(CALIBRATION_METHODS)}, "
                f"got {self.calibration!r}"
            )
        object.__setattr__(self, "params", validate_params(self.kind, self.algorithm, self.params))

    @property
    def kind(self) -> str:
        return TARGETS[self.target].kind

    @property
    def name(self) -> str:
        """The model family: champion and challengers share a name."""
        return f"{self.target.value}-{self.horizon}d"

    @property
    def calibrates(self) -> bool:
        return self.kind == "classification" and self.calibration != "none"

    def estimator(self, algorithm: str | None = None) -> Estimator:
        algorithm = algorithm or self.algorithm
        params = self.params if algorithm == self.algorithm else {}
        return build_estimator(self.kind, algorithm, params, self.seed, self.target.value)

    def describe(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "target": self.target.value,
            "kind": self.kind,
            "horizon": self.horizon,
            "algorithm": self.algorithm,
            "params": dict(self.params),
            "feature_set": self.feature_set,
            "calibration": self.calibration if self.kind == "classification" else None,
            "seed": self.seed,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> TrainingSpec:
        return cls(
            target=Target(d["target"]),
            horizon=int(d["horizon"]),
            algorithm=d["algorithm"],
            feature_set=d["feature_set"],
            params=dict(d.get("params") or {}),
            calibration=d.get("calibration") or "none",
            seed=int(d.get("seed", 7)),
        )


@dataclass
class Dataset:
    frame: pd.DataFrame  # META_COLUMNS + feature columns, sorted by (ts, symbol)
    features: tuple[str, ...]

    def __len__(self) -> int:
        return len(self.frame)

    def X(self, rows: np.ndarray | None = None) -> pd.DataFrame:
        frame = self.frame if rows is None else self.frame.iloc[rows]
        return frame[list(self.features)]

    def y(self, rows: np.ndarray | None = None) -> np.ndarray:
        frame = self.frame if rows is None else self.frame.iloc[rows]
        return frame["y"].to_numpy(dtype=float)

    def positions(self) -> Positions:
        return Positions.build(
            pd.DatetimeIndex(self.frame["ts"]).as_unit("ns").asi8,
            pd.DatetimeIndex(self.frame["label_end"]).as_unit("ns").asi8,
        )

    def keys(self) -> pd.MultiIndex:
        return pd.MultiIndex.from_frame(self.frame[["symbol", "ts"]])

    def restrict(self, keys: pd.MultiIndex) -> Dataset:
        mask = self.keys().isin(keys)
        return Dataset(self.frame.loc[mask].reset_index(drop=True), self.features)

    def describe(self) -> dict[str, Any]:
        f = self.frame
        if len(f) == 0:
            return {"rows": 0}
        return {
            "rows": len(f),
            "symbols": int(f["symbol"].nunique()),
            "sessions": int(f["ts"].nunique()),
            "first_decision": pd.Timestamp(f["ts"].min()).isoformat(),
            "last_decision": pd.Timestamp(f["ts"].max()).isoformat(),
            "last_label_end": pd.Timestamp(f["label_end"].max()).isoformat(),
            "positive_rate": float(f["y"].mean()) if f["y"].isin([0, 1]).all() else None,
        }


def build_dataset(
    store: FeatureStore,
    target: Target,
    horizon: int,
    *,
    as_of: datetime,
    start: datetime | None = None,
    end: datetime | None = None,
    symbols: Sequence[str] | None = None,
) -> Dataset:
    """Feature rows with labels, using only bars available at ``as_of``.

    Decision times are limited to ``[start, end]``; a label may end after
    ``end`` but must be known at ``as_of``. Rows without complete features or
    labels are dropped.
    """
    cutoff = pd.Timestamp(as_of)
    parts = []
    for symbol in symbols or sorted(store.frames):
        bars = store.frames.get(symbol)
        if bars is None or len(bars) == 0:
            continue
        known = pd.to_datetime(bars["available_at"], utc=True) <= cutoff
        bars = bars.loc[known.to_numpy()]
        if len(bars) == 0:
            continue
        feats = store._features(symbol, bars)
        labels = make_labels(bars, target, horizon)
        part = pd.concat([labels, feats], axis=1)
        part.insert(0, "symbol", symbol)
        part.insert(1, "ts", pd.DatetimeIndex(bars.index).tz_convert("UTC"))
        parts.append(part.reset_index(drop=True))
    names = store.names
    if not parts:
        return Dataset(pd.DataFrame(columns=[*META_COLUMNS, *names]), names)
    frame = pd.concat(parts, ignore_index=True)
    frame = frame[list(META_COLUMNS) + list(names)]
    ok = frame["y"].notna() & frame[list(names)].notna().all(axis=1)
    ok &= frame["label_available_at"].notna() & (frame["label_available_at"] <= cutoff)
    if start is not None:
        ok &= frame["ts"] >= pd.Timestamp(start)
    if end is not None:
        ok &= frame["ts"] <= pd.Timestamp(end)
    frame = frame.loc[ok].sort_values(["ts", "symbol"], kind="mergesort").reset_index(drop=True)
    return Dataset(frame, names)


# -- evaluation -----------------------------------------------------------------------


def _metrics(kind: str, y: np.ndarray, pred: np.ndarray, bins: int) -> dict[str, Any]:
    if kind == "classification":
        return classification_metrics(y, pred, bins)
    return regression_metrics(y, pred)


@dataclass
class FoldResult:
    info: dict[str, Any]
    test: np.ndarray
    prediction: np.ndarray  # calibrated (classification with calibration) or raw
    raw: np.ndarray
    baseline: np.ndarray
    calibrator: str | None
    model: Estimator


def _fit_fold(
    ds: Dataset,
    spec: TrainingSpec,
    pos: Positions,
    fold: Fold,
    cal: AICalibrationConfig,
    embargo: int,
) -> FoldResult:
    fit_rows, holdout = fold.train, np.array([], dtype=int)
    calibrator = None
    if spec.calibrates:
        fit_rows, holdout = calibration_split(pos, fold.train, cal.holdout_fraction, embargo)
        calibrator = choose_calibrator(spec.calibration, len(holdout), cal.isotonic_min_samples)
    if len(fit_rows) == 0 or len(fold.test) == 0:
        raise ValueError(f"fold {fold.index} has no training or test rows")
    model = spec.estimator().fit(ds.X(fit_rows), ds.y(fit_rows))
    raw = model.predict(ds.X(fold.test))
    prediction = raw
    if calibrator is not None:
        if len(holdout) == 0:
            raise ValueError(f"fold {fold.index} has no calibration holdout rows")
        calibrator.fit(model.predict(ds.X(holdout)), ds.y(holdout))
        prediction = calibrator.transform(raw)
    baseline = spec.estimator("baseline").fit(ds.X(fold.train), ds.y(fold.train))
    info = fold.describe(pos.sessions)
    info.update(fit_rows=len(fit_rows), calibration_rows=len(holdout))
    return FoldResult(
        info,
        fold.test,
        prediction,
        raw,
        baseline.predict(ds.X(fold.test)),
        getattr(calibrator, "method", None),
        model,
    )


def _iso(ns: int) -> str:
    return pd.Timestamp(ns, tz="UTC").isoformat()


def evaluate(
    ds: Dataset,
    spec: TrainingSpec,
    wf: AIWalkForwardConfig,
    cal: AICalibrationConfig,
    *,
    importance: bool = True,
) -> dict[str, Any]:
    """Walk-forward out-of-sample evaluation of ``spec`` against its baseline."""
    if len(ds) == 0:
        raise ValueError("the dataset is empty: no rows with complete features and labels")
    pos = ds.positions()
    folds = walk_forward_folds(
        pos,
        n_splits=wf.n_splits,
        min_train_sessions=wf.min_train_sessions,
        test_sessions=wf.test_sessions,
        embargo=wf.embargo_sessions,
    )
    kind, primary = spec.kind, PRIMARY_METRIC[spec.kind]
    bins = cal.reliability_bins
    results = [_fit_fold(ds, spec, pos, f, cal, wf.embargo_sessions) for f in folds]

    fold_rows, wins = [], 0
    for r in results:
        y = ds.y(r.test)
        m = _metrics(kind, y, r.prediction, bins)
        b = _metrics(kind, y, r.baseline, bins)
        won = m[primary] < b[primary]
        wins += won
        row = {
            **r.info,
            "test_start": _iso(r.info["test_start"]),
            "test_end": _iso(r.info["test_end"]),
            "model": m,
            "baseline": b,
            "beats_baseline": bool(won),
            "calibrator": r.calibrator,
        }
        if spec.calibrates:
            row["uncalibrated"] = _metrics(kind, y, r.raw, bins)
        fold_rows.append(row)

    test = np.concatenate([r.test for r in results])
    y = ds.y(test)
    pred = np.concatenate([r.prediction for r in results])
    raw = np.concatenate([r.raw for r in results])
    base = np.concatenate([r.baseline for r in results])
    model_m = _metrics(kind, y, pred, bins)
    base_m = _metrics(kind, y, base, bins)
    pooled: dict[str, Any] = {
        "model": model_m,
        "baseline": base_m,
        "primary_metric": primary,
        "skill": skill(model_m[primary], base_m[primary]),
        "fold_win_rate": wins / len(results),
        "folds": len(results),
    }
    report: dict[str, Any] = {
        "folds": fold_rows,
        "pooled": pooled,
        "walk_forward": wf.model_dump(),
        "calibration_config": cal.model_dump(),
    }
    if kind == "classification":
        report["reliability"] = reliability(y, pred, bins)
        if spec.calibrates:
            pooled["uncalibrated"] = _metrics(kind, y, raw, bins)
            report["reliability_uncalibrated"] = reliability(y, raw, bins)
    else:
        report["residual_quantiles"] = residual_quantiles(y - pred)
    if importance and spec.algorithm != "baseline":
        report["permutation_importance"] = permutation_importance(
            ds, spec, results[-1], cal.reliability_bins
        )
    report["oos"] = {"rows": test, "prediction": pred}  # removed before storage
    return report


def permutation_importance(
    ds: Dataset, spec: TrainingSpec, last: FoldResult, bins: int, repeats: int = 3
) -> dict[str, float]:
    """Increase in the primary loss on the last test block when one feature is
    shuffled (out of sample, raw scores; higher = the model relies on it more)."""
    X, y = ds.X(last.test), ds.y(last.test)
    primary = PRIMARY_METRIC[spec.kind]
    reference = _metrics(spec.kind, y, last.raw, bins)[primary]
    rng = np.random.default_rng(spec.seed)
    out = {}
    for name in ds.features:
        losses = []
        for _ in range(repeats):
            shuffled = X.copy()
            shuffled[name] = rng.permutation(shuffled[name].to_numpy())
            losses.append(_metrics(spec.kind, y, last.model.predict(shuffled), bins)[primary])
        out[name] = float(np.mean(losses) - reference)
    return dict(sorted(out.items(), key=lambda kv: -kv[1]))


# -- the deployable model ----------------------------------------------------------------


@dataclass
class TrainedModel:
    """What is stored (signed) in the registry and loaded for predictions."""

    spec: dict[str, Any]
    kind: str
    features: tuple[str, ...]
    estimator: Estimator
    calibrator: Any | None
    calibration_method: str | None
    residual_quantiles: dict[str, float]
    trained_rows: int
    first_decision: str
    last_decision: str
    library_versions: dict[str, str]

    @property
    def calibrated(self) -> bool:
        return self.calibrator is not None

    def predict(self, X: pd.DataFrame) -> dict[str, np.ndarray]:
        X = X[list(self.features)]
        raw = self.estimator.predict(X)
        if self.kind == "classification":
            value = self.calibrator.transform(raw) if self.calibrator is not None else raw
            return {"raw": raw, "value": value}
        out = {"raw": raw, "value": raw}
        for q in ("q10", "q90"):
            if q in self.residual_quantiles:
                out[q] = raw + self.residual_quantiles[q]
        return out


def library_versions() -> dict[str, str]:
    return {
        "python": platform.python_version(),
        "scikit-learn": sklearn.__version__,
        "numpy": np.__version__,
        "pandas": pd.__version__,
        "xgboost": _xgboost_version(),
    }


def _xgboost_version() -> str:
    try:
        import xgboost

        return str(xgboost.__version__)
    except ImportError:  # pragma: no cover - xgboost is a declared dependency
        return ""


def fit_final(
    ds: Dataset,
    spec: TrainingSpec,
    cal: AICalibrationConfig,
    embargo: int,
    residuals: dict[str, float] | None = None,
) -> tuple[TrainedModel, dict[str, Any]]:
    """Fit the deployable model on every row (minus the calibration holdout)."""
    if len(ds) == 0:
        raise ValueError("the dataset is empty")
    pos = ds.positions()
    rows = np.arange(len(ds))
    fit_rows, holdout = rows, np.array([], dtype=int)
    calibrator = None
    if spec.calibrates:
        fit_rows, holdout = calibration_split(pos, rows, cal.holdout_fraction, embargo)
        calibrator = choose_calibrator(spec.calibration, len(holdout), cal.isotonic_min_samples)
    model = spec.estimator().fit(ds.X(fit_rows), ds.y(fit_rows))
    info: dict[str, Any] = {"fit_rows": len(fit_rows), "calibration_rows": len(holdout)}
    if calibrator is not None:
        raw = model.predict(ds.X(holdout))
        calibrator.fit(raw, ds.y(holdout))
        # Metrics of the raw scores on data the model did not see; the calibrated
        # scores on this holdout would be in-sample for the calibrator, so the
        # out-of-sample calibration figures come from the walk-forward folds.
        info["holdout_uncalibrated"] = classification_metrics(
            ds.y(holdout), raw, cal.reliability_bins
        )
    trained = TrainedModel(
        spec=spec.describe(),
        kind=spec.kind,
        features=ds.features,
        estimator=model,
        calibrator=calibrator,
        calibration_method=getattr(calibrator, "method", None),
        residual_quantiles=dict(residuals or {}),
        trained_rows=len(fit_rows),
        first_decision=pd.Timestamp(ds.frame["ts"].min()).isoformat(),
        last_decision=pd.Timestamp(ds.frame["ts"].max()).isoformat(),
        library_versions=library_versions(),
    )
    return trained, info


# -- validation -----------------------------------------------------------------------


def _check(name: str, passed: bool, detail: str, **values: Any) -> dict[str, Any]:
    return {"name": name, "passed": bool(passed), "detail": detail, **values}


def validate(
    report: dict[str, Any],
    spec: TrainingSpec,
    *,
    synthetic: bool,
    cfg: AIValidationConfig,
) -> dict[str, Any]:
    """Every check must pass before a model can be approved."""
    pooled = report["pooled"]
    model = pooled["model"]
    checks = []
    checks.append(
        _check(
            "candidate_model",
            spec.algorithm != "baseline",
            "baselines are references for comparison, not candidates for use",
            value=spec.algorithm,
        )
    )
    checks.append(
        _check(
            "oos_samples",
            model["n"] >= cfg.min_oos_samples,
            f"{model['n']} out-of-sample predictions (need {cfg.min_oos_samples})",
            value=model["n"],
            threshold=cfg.min_oos_samples,
        )
    )
    s = pooled["skill"]
    checks.append(
        _check(
            "beats_baseline",
            s is not None and np.isfinite(s) and s > cfg.min_skill,
            f"out-of-sample {pooled['primary_metric']} skill vs baseline {s:+.4f} "
            f"(must exceed {cfg.min_skill})",
            value=s,
            threshold=cfg.min_skill,
        )
    )
    checks.append(
        _check(
            "fold_consistency",
            pooled["fold_win_rate"] >= cfg.min_fold_win_rate,
            f"beats the baseline in {pooled['fold_win_rate']:.0%} of {pooled['folds']} folds "
            f"(need {cfg.min_fold_win_rate:.0%})",
            value=pooled["fold_win_rate"],
            threshold=cfg.min_fold_win_rate,
        )
    )
    if spec.kind == "classification":
        checks.append(
            _check(
                "calibrated",
                spec.calibrates,
                "probabilities are calibrated on held-out data"
                if spec.calibrates
                else "probabilities are uncalibrated scores; calibration is required for use",
                value=spec.calibration,
            )
        )
        ece = model["ece"]
        checks.append(
            _check(
                "calibration_error",
                ece is not None and np.isfinite(ece) and ece <= cfg.max_calibration_error,
                f"out-of-sample expected calibration error {ece:.4f} "
                f"(at most {cfg.max_calibration_error})",
                value=ece,
                threshold=cfg.max_calibration_error,
            )
        )
        a = model["auc"]
        checks.append(
            _check(
                "plausibility",
                a is not None and a <= cfg.max_plausible_auc,
                f"out-of-sample AUC {a if a is not None else float('nan'):.3f}; above "
                f"{cfg.max_plausible_auc} is treated as suspected look-ahead leakage, not skill",
                value=a,
                threshold=cfg.max_plausible_auc,
            )
        )
    checks.append(
        _check(
            "real_data",
            (not synthetic) or cfg.allow_synthetic_data,
            "trained on synthetic data: allowed only because ai.validation."
            "allow_synthetic_data is set (tests and demos only)"
            if synthetic and cfg.allow_synthetic_data
            else (
                "trained on synthetic data: not eligible for approval"
                if synthetic
                else "trained on stored market data"
            ),
            value=synthetic,
        )
    )
    return {"passed": all(c["passed"] for c in checks), "checks": checks}
