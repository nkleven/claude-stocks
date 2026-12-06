"""Out-of-sample metrics and probability calibration.

Classification: log loss, Brier score, AUC, accuracy, expected calibration error
(ECE) and a reliability table (predicted vs observed frequency per bin).
Regression: MSE, MAE, Spearman rank correlation (information coefficient) and
empirical residual quantiles, used for prediction intervals.

Calibrators are fitted only on held-out data (see ``splits.calibration_split``).
"""

from __future__ import annotations

import math
import warnings
from typing import Any

import numpy as np
from scipy.stats import spearmanr
from sklearn.isotonic import IsotonicRegression
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import roc_auc_score

EPS = 1e-6


def _clip(p: np.ndarray) -> np.ndarray:
    return np.clip(np.asarray(p, dtype=float), EPS, 1 - EPS)


def log_loss(y: np.ndarray, p: np.ndarray) -> float:
    p = _clip(p)
    y = np.asarray(y, dtype=float)
    return float(-np.mean(y * np.log(p) + (1 - y) * np.log(1 - p)))


def brier(y: np.ndarray, p: np.ndarray) -> float:
    return float(np.mean((np.asarray(p, dtype=float) - np.asarray(y, dtype=float)) ** 2))


def auc(y: np.ndarray, p: np.ndarray) -> float | None:
    y = np.asarray(y)
    if len(np.unique(y)) < 2:
        return None
    return float(roc_auc_score(y, p))


def reliability(y: np.ndarray, p: np.ndarray, bins: int = 10) -> list[dict[str, Any]]:
    """Equal-width bins over [0, 1]: count, mean predicted probability and observed
    frequency of the positive class. Empty bins are omitted."""
    y = np.asarray(y, dtype=float)
    p = np.asarray(p, dtype=float)
    edges = np.linspace(0.0, 1.0, bins + 1)
    which = np.clip(np.digitize(p, edges[1:-1], right=False), 0, bins - 1)
    out = []
    for b in range(bins):
        mask = which == b
        n = int(mask.sum())
        if n == 0:
            continue
        out.append(
            {
                "lower": float(edges[b]),
                "upper": float(edges[b + 1]),
                "count": n,
                "mean_predicted": float(p[mask].mean()),
                "observed_rate": float(y[mask].mean()),
            }
        )
    return out


def expected_calibration_error(y: np.ndarray, p: np.ndarray, bins: int = 10) -> float:
    table = reliability(y, p, bins)
    total = sum(row["count"] for row in table)
    if total == 0:
        return float("nan")
    return float(
        sum(row["count"] * abs(row["mean_predicted"] - row["observed_rate"]) for row in table)
        / total
    )


def classification_metrics(y: np.ndarray, p: np.ndarray, bins: int = 10) -> dict[str, Any]:
    y = np.asarray(y, dtype=float)
    p = np.asarray(p, dtype=float)
    return {
        "n": len(y),
        "base_rate": float(y.mean()) if len(y) else None,
        "mean_predicted": float(p.mean()) if len(p) else None,
        "log_loss": log_loss(y, p),
        "brier": brier(y, p),
        "auc": auc(y, p),
        "accuracy": float(np.mean((p >= 0.5) == (y == 1))),
        "ece": expected_calibration_error(y, p, bins),
    }


def regression_metrics(y: np.ndarray, pred: np.ndarray) -> dict[str, Any]:
    y = np.asarray(y, dtype=float)
    pred = np.asarray(pred, dtype=float)
    resid = y - pred
    ic = None
    if len(y) > 2 and np.ptp(pred) > 0 and np.ptp(y) > 0:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")  # near-constant input: undefined, reported as None
            value = float(spearmanr(pred, y).statistic)
        ic = value if math.isfinite(value) else None
    return {
        "n": len(y),
        "mse": float(np.mean(resid**2)),
        "mae": float(np.mean(np.abs(resid))),
        "ic": ic,
        "mean_target": float(y.mean()) if len(y) else None,
        "mean_predicted": float(pred.mean()) if len(pred) else None,
    }


PRIMARY_METRIC = {"classification": "log_loss", "regression": "mse"}


def skill(model_loss: float, baseline_loss: float) -> float:
    """Relative improvement over the baseline: 1 - loss / baseline loss (> 0 is better)."""
    if not math.isfinite(baseline_loss) or baseline_loss <= 0:
        return float("nan")
    return 1.0 - model_loss / baseline_loss


# -- calibration ---------------------------------------------------------------------


class PlattCalibrator:
    """Logistic regression on the logit of the raw score (Platt scaling)."""

    method = "platt"

    def __init__(self) -> None:
        self._lr = LogisticRegression(C=1e6, max_iter=1000)
        self._constant: float | None = None

    @staticmethod
    def _logit(p: np.ndarray) -> np.ndarray:
        p = _clip(p)
        return np.log(p / (1 - p)).reshape(-1, 1)

    def fit(self, p: np.ndarray, y: np.ndarray) -> PlattCalibrator:
        y = np.asarray(y, dtype=float)
        if len(np.unique(y)) < 2:
            self._constant = float(y.mean()) if len(y) else 0.5
            return self
        self._lr.fit(self._logit(p), y.astype(int))
        return self

    def transform(self, p: np.ndarray) -> np.ndarray:
        if self._constant is not None:
            return np.full(len(p), self._constant)
        return self._lr.predict_proba(self._logit(p))[:, 1]


# Isotonic regression maps the extreme score bins to exactly 0 or 1 when every
# holdout row there has the same outcome; for market outcomes that is never a
# credible probability, so its output is bounded.
ISOTONIC_BOUNDS = (0.01, 0.99)


class IsotonicCalibrator:
    """Monotone, non-parametric calibration (needs more data than Platt); output
    bounded to ``ISOTONIC_BOUNDS``."""

    method = "isotonic"

    def __init__(self) -> None:
        self._iso = IsotonicRegression(
            y_min=ISOTONIC_BOUNDS[0], y_max=ISOTONIC_BOUNDS[1], out_of_bounds="clip"
        )

    def fit(self, p: np.ndarray, y: np.ndarray) -> IsotonicCalibrator:
        self._iso.fit(np.asarray(p, dtype=float), np.asarray(y, dtype=float))
        return self

    def transform(self, p: np.ndarray) -> np.ndarray:
        return self._iso.predict(np.asarray(p, dtype=float))


def choose_calibrator(method: str, n_holdout: int, isotonic_min: int):
    """The calibrator for ``method`` (``auto`` picks by holdout size); None for ``none``."""
    if method == "none":
        return None
    if method == "isotonic" or (method == "auto" and n_holdout >= isotonic_min):
        return IsotonicCalibrator()
    if method in ("platt", "auto"):
        return PlattCalibrator()
    raise ValueError(f"unknown calibration method {method!r}")


def residual_quantiles(resid: np.ndarray) -> dict[str, float]:
    resid = np.asarray(resid, dtype=float)
    if len(resid) == 0:
        return {}
    qs = (0.05, 0.1, 0.25, 0.5, 0.75, 0.9, 0.95)
    return {f"q{int(q * 100):02d}": float(np.quantile(resid, q)) for q in qs}
