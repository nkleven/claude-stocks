"""Model algorithms. Baselines come first: a model is only interesting if it beats
them out of sample.

Classification (probability of the positive class):

* ``baseline``: the training base rate, for every row.
* ``logistic``: standardized features, L2-regularized logistic regression.
* ``gbm``: shallow histogram gradient-boosted trees (scikit-learn's
  ``HistGradientBoostingClassifier``), with conservative defaults.
* ``xgboost``: XGBoost gradient-boosted trees (the primary model family from
  Phase 8 onwards), shallow and strongly regularized, single-threaded so the
  same data and seed give the same model. Per-row explanations are exact
  tree SHAP contributions.

Regression:

* ``baseline``: the training mean; for ``volatility`` targets the trailing
  20-session volatility (persistence) plus the mean training bias instead,
  which is a much harder baseline to beat.
* ``ridge``: standardized features, ridge regression.
* ``gbm``: ``HistGradientBoostingRegressor``.
* ``xgboost``: ``XGBRegressor`` (squared error).

Future PyTorch models plug in the same way: an ``Estimator`` subclass with
``fit``/``predict`` and a parameter model registered in ``ALGORITHMS``.

Parameters are validated (unknown keys and out-of-range values are rejected).
Every algorithm is deterministic for a given seed.
"""

from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sklearn.ensemble import HistGradientBoostingClassifier, HistGradientBoostingRegressor
from sklearn.linear_model import LogisticRegression, Ridge
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

from backend.core.config import format_validation_errors


class _Params(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class NoParams(_Params):
    pass


class LogisticParams(_Params):
    C: float = Field(default=0.1, gt=0, le=1e4)


class RidgeParams(_Params):
    alpha: float = Field(default=10.0, ge=0, le=1e6)


class GBMParams(_Params):
    max_depth: int = Field(default=3, ge=1, le=8)
    learning_rate: float = Field(default=0.05, gt=0, le=1)
    max_iter: int = Field(default=200, ge=10, le=2000)
    min_samples_leaf: int = Field(default=100, ge=5, le=100_000)
    l2_regularization: float = Field(default=1.0, ge=0, le=100)


class XGBParams(_Params):
    max_depth: int = Field(default=3, ge=1, le=8)
    learning_rate: float = Field(default=0.05, gt=0, le=1)
    n_estimators: int = Field(default=200, ge=10, le=2000)
    min_child_weight: float = Field(default=50.0, ge=1, le=100_000)
    subsample: float = Field(default=0.8, gt=0, le=1)
    colsample_bytree: float = Field(default=0.8, gt=0, le=1)
    reg_lambda: float = Field(default=5.0, ge=0, le=1000)
    reg_alpha: float = Field(default=0.0, ge=0, le=1000)


ALGORITHMS: dict[str, dict[str, type[_Params]]] = {
    "classification": {
        "baseline": NoParams,
        "logistic": LogisticParams,
        "gbm": GBMParams,
        "xgboost": XGBParams,
    },
    "regression": {
        "baseline": NoParams,
        "ridge": RidgeParams,
        "gbm": GBMParams,
        "xgboost": XGBParams,
    },
}


def validate_params(kind: str, algorithm: str, params: dict[str, Any] | None) -> dict[str, Any]:
    choices = ALGORITHMS[kind]
    if algorithm not in choices:
        raise ValueError(
            f"algorithm {algorithm!r} is not available for {kind} targets "
            f"(choose from: {', '.join(choices)})"
        )
    try:
        return choices[algorithm].model_validate(params or {}).model_dump()
    except ValidationError as exc:
        raise ValueError(
            f"invalid parameters for {algorithm}:\n{format_validation_errors(exc)}"
        ) from None


class Estimator:
    """Common interface: ``fit(X, y)``, ``predict(X)`` (probability or value)."""

    algorithm = ""

    def fit(self, X: pd.DataFrame, y: np.ndarray) -> Estimator:  # pragma: no cover
        raise NotImplementedError

    def predict(self, X: pd.DataFrame) -> np.ndarray:  # pragma: no cover
        raise NotImplementedError

    def contributions(self, X: pd.DataFrame) -> dict[str, float] | None:
        """Per-feature contributions to one row's output, where the model allows it."""
        return None


class ConstantClassifier(Estimator):
    algorithm = "baseline"

    def fit(self, X, y):
        self.rate = float(np.mean(y)) if len(y) else 0.5
        return self

    def predict(self, X):
        return np.full(len(X), self.rate)


class MeanRegressor(Estimator):
    algorithm = "baseline"

    def fit(self, X, y):
        self.mean = float(np.mean(y)) if len(y) else 0.0
        return self

    def predict(self, X):
        return np.full(len(X), self.mean)


class PersistenceVolatility(Estimator):
    """log(trailing 20-session volatility) + the mean training bias."""

    algorithm = "baseline"

    @staticmethod
    def _base(X: pd.DataFrame) -> np.ndarray:
        vol = X["vol_20"].to_numpy(dtype=float)
        return np.log(np.where(vol > 0, vol, np.nan))

    def fit(self, X, y):
        base = self._base(X)
        ok = np.isfinite(base)
        self.bias = float(np.mean(np.asarray(y)[ok] - base[ok])) if ok.any() else 0.0
        self.fallback = float(np.mean(y)) if len(y) else 0.0
        return self

    def predict(self, X):
        base = self._base(X)
        return np.where(np.isfinite(base), base + self.bias, self.fallback)


class _Linear(Estimator):
    def __init__(self, model):
        self.pipe = make_pipeline(StandardScaler(), model)

    def _coefs(self) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        scaler, model = self.pipe[0], self.pipe[1]
        coef = np.ravel(model.coef_)
        return coef, scaler.mean_, scaler.scale_

    def contributions(self, X):
        coef, mean, scale = self._coefs()
        z = (X.iloc[-1].to_numpy(dtype=float) - mean) / scale
        return {name: float(v) for name, v in zip(X.columns, coef * z, strict=True)}


class LogisticModel(_Linear):
    algorithm = "logistic"

    def __init__(self, C: float, seed: int):
        super().__init__(LogisticRegression(C=C, max_iter=2000, random_state=seed))

    def fit(self, X, y):
        self.pipe.fit(X.to_numpy(dtype=float), np.asarray(y).astype(int))
        return self

    def predict(self, X):
        return self.pipe.predict_proba(X.to_numpy(dtype=float))[:, 1]


class RidgeModel(_Linear):
    algorithm = "ridge"

    def __init__(self, alpha: float, seed: int):
        super().__init__(Ridge(alpha=alpha))

    def fit(self, X, y):
        self.pipe.fit(X.to_numpy(dtype=float), np.asarray(y, dtype=float))
        return self

    def predict(self, X):
        return self.pipe.predict(X.to_numpy(dtype=float))


class GBMClassifier(Estimator):
    algorithm = "gbm"

    def __init__(self, seed: int, **params):
        self.model = HistGradientBoostingClassifier(
            early_stopping=False, random_state=seed, **params
        )

    def fit(self, X, y):
        y = np.asarray(y).astype(int)
        if len(np.unique(y)) < 2:
            raise ValueError("the training data has only one class")
        self.model.fit(X.to_numpy(dtype=float), y)
        return self

    def predict(self, X):
        return self.model.predict_proba(X.to_numpy(dtype=float))[:, 1]


class GBMRegressor(Estimator):
    algorithm = "gbm"

    def __init__(self, seed: int, **params):
        self.model = HistGradientBoostingRegressor(
            early_stopping=False, random_state=seed, **params
        )

    def fit(self, X, y):
        self.model.fit(X.to_numpy(dtype=float), np.asarray(y, dtype=float))
        return self

    def predict(self, X):
        return self.model.predict(X.to_numpy(dtype=float))


class _XGB(Estimator):
    algorithm = "xgboost"

    @staticmethod
    def _common(seed: int, params: dict[str, Any]) -> dict[str, Any]:
        return {
            **params,
            "tree_method": "hist",
            "n_jobs": 1,  # deterministic and does not oversubscribe the CPU
            "random_state": seed,
            "verbosity": 0,
        }

    def _matrix(self, X: pd.DataFrame) -> np.ndarray:
        return X.to_numpy(dtype=float)

    def contributions(self, X):
        import xgboost as xgb

        row = xgb.DMatrix(self._matrix(X.iloc[[-1]]), feature_names=list(X.columns))
        contrib = self.model.get_booster().predict(row, pred_contribs=True)[0]
        # The last column is the bias term.
        return {name: float(v) for name, v in zip(X.columns, contrib[:-1], strict=True)}


class XGBClassifierModel(_XGB):
    def __init__(self, seed: int, **params):
        from xgboost import XGBClassifier

        self.model = XGBClassifier(
            objective="binary:logistic", eval_metric="logloss", **self._common(seed, params)
        )

    def fit(self, X, y):
        y = np.asarray(y).astype(int)
        if len(np.unique(y)) < 2:
            raise ValueError("the training data has only one class")
        self.model.fit(self._matrix(X), y)
        return self

    def predict(self, X):
        return self.model.predict_proba(self._matrix(X))[:, 1]


class XGBRegressorModel(_XGB):
    def __init__(self, seed: int, **params):
        from xgboost import XGBRegressor

        self.model = XGBRegressor(objective="reg:squarederror", **self._common(seed, params))

    def fit(self, X, y):
        self.model.fit(self._matrix(X), np.asarray(y, dtype=float))
        return self

    def predict(self, X):
        return self.model.predict(self._matrix(X)).astype(float)


def build_estimator(
    kind: str, algorithm: str, params: dict[str, Any], seed: int, target: str
) -> Estimator:
    params = validate_params(kind, algorithm, params)
    if kind == "classification":
        if algorithm == "baseline":
            return ConstantClassifier()
        if algorithm == "logistic":
            return LogisticModel(seed=seed, **params)
        if algorithm == "xgboost":
            return XGBClassifierModel(seed, **params)
        return GBMClassifier(seed, **params)
    if algorithm == "baseline":
        return PersistenceVolatility() if target == "volatility" else MeanRegressor()
    if algorithm == "ridge":
        return RidgeModel(seed=seed, **params)
    if algorithm == "xgboost":
        return XGBRegressorModel(seed, **params)
    return GBMRegressor(seed, **params)
