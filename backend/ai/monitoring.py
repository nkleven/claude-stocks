"""Continuous evaluation of logged model predictions (Section 11).

1. ``resolve``: once a prediction's label is complete (its ``label_due``
   session has closed and the bars are stored), compute the realized label
   with the *same* function training used (``labels.make_labels``) and store
   it. A label that cannot be computed (missing bars) stays unresolved; nothing
   is estimated.
2. ``report``: per model, over the most recent resolved predictions:
   classification: accuracy, Brier, log loss, ECE and a reliability table;
   regression: MAE, RMSE, bias and rank correlation (expected vs actual).
   The same metrics from the model's walk-forward validation are shown next to
   them. Breakdowns by regime use the recorded market regime of the decision
   session.
3. Drift: *performance drift* when the live primary metric is worse than the
   validation baseline's (no skill live), *calibration drift* when live ECE
   exceeds ``ai.validation.max_calibration_error``, and *feature drift* by the
   population stability index of each logged input between the oldest and the
   newest halves of the logged predictions (a live reference; the training
   distribution is not stored).

Findings are reported and notified (``model_drift``). Nothing here retires,
retrains or promotes a model, or changes a limit: an administrator decides.
"""

from __future__ import annotations

import math
from collections import defaultdict
from contextlib import nullcontext
from datetime import date, datetime
from typing import Any

import numpy as np
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.ai.labels import Target, make_labels
from backend.ai.metrics import classification_metrics, regression_metrics, reliability
from backend.core.calendar import TradingCalendar
from backend.core.clock import Clock, ensure_utc
from backend.core.config import LoadedTradingConfig
from backend.core.events import EventKind, EventSink, safe_emit
from backend.core.logging import get_logger
from backend.core.provenance import json_safe
from backend.data.history import load_daily
from backend.database.models import MarketRegimeRecord, MLModel, PredictionLog
from backend.database.session import Database

log = get_logger(__name__)

CLASSIFICATION = {Target.DIRECTION.value, Target.ADVERSE_MOVE.value, Target.TREND.value}


def psi(reference: np.ndarray, current: np.ndarray, bins: int = 10) -> float | None:
    """Population stability index of ``current`` against ``reference`` (quantile
    bins of the reference; a small floor avoids log(0))."""
    reference = reference[np.isfinite(reference)]
    current = current[np.isfinite(current)]
    if len(reference) < bins or len(current) < bins:
        return None
    edges = np.unique(np.quantile(reference, np.linspace(0, 1, bins + 1)))
    if len(edges) < 3:
        return None
    edges[0], edges[-1] = -np.inf, np.inf
    ref = np.histogram(reference, edges)[0] / len(reference)
    cur = np.histogram(current, edges)[0] / len(current)
    ref, cur = np.clip(ref, 1e-4, None), np.clip(cur, 1e-4, None)
    return float(np.sum((cur - ref) * np.log(cur / ref)))


class PredictionMonitor:
    def __init__(
        self,
        db: Database,
        trading: LoadedTradingConfig,
        clock: Clock,
        calendar: TradingCalendar,
        events: EventSink | None = None,
    ):
        self.db = db
        self.trading = trading
        self.config = trading.config
        self.cfg = trading.config.ai.monitoring
        self.clock = clock
        self.calendar = calendar
        self.events = events

    # -- outcomes ------------------------------------------------------------------------

    def resolve(self, as_of: datetime | None = None) -> dict[str, Any]:
        as_of = ensure_utc(as_of or self.clock.now())
        last = self.calendar.last_completed_session(as_of)
        resolved = pending = 0
        with self.db.session() as s:
            rows = list(
                s.scalars(
                    select(PredictionLog).where(
                        PredictionLog.actual.is_(None), PredictionLog.label_due <= last
                    )
                )
            )
            by_symbol: dict[str, list[PredictionLog]] = defaultdict(list)
            for r in rows:
                by_symbol[r.symbol].append(r)
            for symbol, logs in by_symbol.items():
                oldest = min(ensure_utc(r.bar_ts) for r in logs)
                need = len(self.calendar.sessions(oldest.date(), last)) + 40
                frame = load_daily(s, self.config, [symbol], as_of, need).frames.get(symbol)
                labels_cache: dict[tuple[str, int], Any] = {}
                for r in logs:
                    if frame is None:
                        pending += 1
                        continue
                    key = (r.target, r.horizon)
                    if key not in labels_cache:
                        labels_cache[key] = make_labels(frame, Target(r.target), r.horizon)
                    labels = labels_cache[key]
                    ts = ensure_utc(r.bar_ts)
                    y = labels["y"].get(ts) if ts in labels.index else None
                    if y is None or not math.isfinite(float(y)):
                        pending += 1
                        continue
                    r.actual = float(y)
                    r.evaluated_at = self.clock.now()
                    resolved += 1
        return {"resolved": resolved, "pending": pending, "through_session": last.isoformat()}

    # -- report --------------------------------------------------------------------------

    def report(
        self,
        model_id: int | None = None,
        *,
        session: Session | None = None,
    ) -> list[dict[str, Any]]:
        with self.db.session() if session is None else nullcontext(session) as s:
            q = select(MLModel).where(MLModel.status.in_(("production", "retired")))
            if model_id is not None:
                q = select(MLModel).where(MLModel.id == model_id)
            models = list(s.scalars(q.order_by(MLModel.id)))
            regimes = {r.session_date: r.regime for r in s.scalars(select(MarketRegimeRecord))}
            out = []
            for m in models:
                logs = list(
                    s.scalars(
                        select(PredictionLog)
                        .where(PredictionLog.model_id == m.id)
                        .order_by(PredictionLog.bar_ts, PredictionLog.id)
                    )
                )
                out.append(self._model_report(m, logs, regimes))
        return json_safe(out)

    def _model_report(
        self, m: MLModel, logs: list[PredictionLog], regimes: dict[date, str]
    ) -> dict[str, Any]:
        done = [r for r in logs if r.actual is not None][-self.cfg.window :]
        classification = m.kind == "classification"
        pooled = (m.evaluation or {}).get("pooled", {})
        report: dict[str, Any] = {
            "model_id": m.id,
            "name": m.name,
            "version": m.version,
            "status": m.status,
            "target": m.target,
            "horizon": m.horizon,
            "predictions_logged": len(logs),
            "resolved": len(done),
            "validation": pooled.get("model"),
            "validation_baseline": pooled.get("baseline"),
            "live": None,
            "by_regime": {},
            "drift": [],
            "feature_psi": {},
        }
        if done:
            y = np.array([r.actual for r in done], dtype=float)
            p = np.array([r.value for r in done], dtype=float)
            report["live"] = (
                {**classification_metrics(y, p), "reliability": reliability(y, p)}
                if classification
                else {
                    **regression_metrics(y, p),
                    "rmse": float(np.sqrt(np.mean((y - p) ** 2))),
                    "bias": float(np.mean(p - y)),
                }
            )
            groups: dict[str, list[PredictionLog]] = defaultdict(list)
            for r in done:
                d = self.calendar.local_date(ensure_utc(r.bar_ts))
                groups[regimes.get(d, "not_recorded")].append(r)
            for regime, rows in groups.items():
                yy = np.array([r.actual for r in rows], dtype=float)
                pp = np.array([r.value for r in rows], dtype=float)
                report["by_regime"][regime] = (
                    {
                        "n": len(rows),
                        "accuracy": float(np.mean((pp >= 0.5) == (yy == 1))),
                        "mean_predicted": float(pp.mean()),
                        "observed_rate": float(yy.mean()),
                    }
                    if classification
                    else {
                        "n": len(rows),
                        "mean_predicted": float(pp.mean()),
                        "mean_actual": float(yy.mean()),
                    }
                )
        report["drift"] = self._drift(report, classification)
        report["feature_psi"] = self._feature_psi(logs)
        for name, value in report["feature_psi"].items():
            if value is not None and value >= self.cfg.psi_alert:
                report["drift"].append(
                    {
                        "kind": "feature",
                        "feature": name,
                        "psi": value,
                        "message": f"input {name} shifted (PSI {value:.2f})",
                    }
                )
        if report["resolved"] < self.cfg.min_observations:
            report["note"] = (
                f"{report['resolved']} resolved predictions; performance and calibration "
                f"verdicts need {self.cfg.min_observations}"
            )
        return report

    def _drift(self, report: dict[str, Any], classification: bool) -> list[dict[str, Any]]:
        live, base = report["live"], report["validation_baseline"]
        if live is None or report["resolved"] < self.cfg.min_observations:
            return []
        out = []
        primary = "log_loss" if classification else "mse"
        if base and base.get(primary) is not None and live.get(primary) is not None:
            if live[primary] >= base[primary]:
                out.append(
                    {
                        "kind": "performance",
                        "metric": primary,
                        "live": live[primary],
                        "validation_baseline": base[primary],
                        "message": f"live {primary} {live[primary]:.4f} is no better than the "
                        f"validation baseline {base[primary]:.4f}",
                    }
                )
        max_ece = self.config.ai.validation.max_calibration_error
        if classification and live.get("ece") is not None and live["ece"] > max_ece:
            out.append(
                {
                    "kind": "calibration",
                    "live_ece": live["ece"],
                    "limit": max_ece,
                    "message": f"live calibration error {live['ece']:.3f} above {max_ece}",
                }
            )
        return out

    def _feature_psi(self, logs: list[PredictionLog]) -> dict[str, float | None]:
        with_features = [r for r in logs if r.features]
        if len(with_features) < 2 * self.cfg.psi_bins:
            return {}
        half = len(with_features) // 2
        ref, cur = with_features[:half], with_features[half:]
        names = sorted(set().union(*(r.features.keys() for r in with_features)))
        out = {}
        for name in names:
            a = np.array([float(r.features.get(name, np.nan)) for r in ref], dtype=float)
            b = np.array([float(r.features.get(name, np.nan)) for r in cur], dtype=float)
            out[name] = psi(a, b, self.cfg.psi_bins)
        return out

    # -- scheduled -----------------------------------------------------------------------

    def run(self, as_of: datetime | None = None) -> dict[str, Any]:
        """Resolve due labels, report, and notify drift findings (de-duplicated)."""
        resolved = self.resolve(as_of)
        reports = self.report()
        drifting = [r for r in reports if r["drift"]]
        for r in drifting:
            kinds = sorted({d["kind"] for d in r["drift"]})
            safe_emit(
                self.events,
                EventKind.MODEL_DRIFT,
                f"Model drift: {r['name']} v{r['version']}",
                "\n".join(d["message"] for d in r["drift"])
                + "\nNo automatic action is taken; review the model (retire, retrain or keep).",
                details={"model_id": r["model_id"], "kinds": kinds},
                dedup_key=f"drift:{r['model_id']}:{','.join(kinds)}:{resolved['through_session']}",
            )
        return {**resolved, "models": len(reports), "drifting": [r["model_id"] for r in drifting]}
