"""Model training, the model registry and predictions.

* ``plan`` validates a training request; ``train`` loads the stored bars that
  were available at the planning time, evaluates the specification walk-forward
  against its baseline, validates it, fits the deployable model, signs it and
  stores it as a **candidate**. Default-off paper automation adds stricter
  promotion gates; it never establishes the first champion.
* ``approve`` (administrator) needs a model that passed every validation check.
* ``compare`` evaluates a challenger and the current champion on identical rows
  and folds. ``promote`` (administrator) needs an approved model and a won
  comparison against the current champion; the champion is retired and
  remembered so ``rollback`` (a status change) can restore it.
* ``predict`` uses the production model of a family (or, labelled as such, any
  model by id) on features computed from bars available at ``as_of``.

Model outputs are research and strategy inputs only. This module cannot reach
a broker or the risk controls, and it never changes a risk limit or a rule.
"""

from __future__ import annotations

import math
import threading
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

import numpy as np
import pandas as pd
from sqlalchemy.orm import Session

from backend.ai import artifacts
from backend.ai.features import (
    DESCRIPTIONS,
    LOOKBACK_BARS,
    SENTIMENT_FEATURES,
    ArticleScores,
    FeatureStore,
    feature_names,
)
from backend.ai.forecast import HorizonForecast, best_horizon, combine, family
from backend.ai.labels import TARGETS, Target, parse_target
from backend.ai.monitoring import PredictionMonitor
from backend.ai.sentiment import LEXICON, article_text, combined_score, provider_score
from backend.ai.training import (
    TrainedModel,
    TrainingSpec,
    build_dataset,
    evaluate,
    fit_final,
    validate,
)
from backend.core.calendar import TradingCalendar
from backend.core.clock import Clock
from backend.core.config import LoadedTradingConfig, normalize_symbol
from backend.core.enums import TradingMode
from backend.core.errors import ModelArtifactError, ModelRegistryError
from backend.core.logging import get_logger
from backend.core.provenance import data_fingerprint, is_synthetic, json_safe
from backend.database.models import MLModel, MLModelComparison
from backend.database.repositories.market import BarRepository, InstrumentRepository
from backend.database.repositories.ml import (
    ComparisonRepository,
    ModelEventRepository,
    ModelRepository,
)
from backend.database.repositories.system import AuditRepository
from backend.database.repositories.text import NewsQueryRepository
from backend.database.session import Database

log = get_logger(__name__)

# One training or comparison at a time per process. Gradient boosting (OpenMP) and
# BLAS use every core; concurrent fits oversubscribe them and slow down by an order
# of magnitude or more (two concurrent fits on 4 cores took over 20x longer). Across
# processes, limit threads with OMP_NUM_THREADS (docs/SETUP.md).
_FIT_LOCK = threading.Lock()

SYNTHETIC_MODEL_WARNING = (
    "TRAINED ON SYNTHETIC TEST DATA: these figures are not market results and say "
    "nothing about how the model would perform."
)
DISCLAIMER = (
    "A statistical estimate from historical data, not a recommendation or a promise of "
    "returns. Model outputs are inputs to strategies only; every order still passes the "
    "risk engine."
)
STATUSES = ("candidate", "approved", "production", "retired")


@dataclass(frozen=True)
class TrainingPlan:
    spec: TrainingSpec
    symbols: list[str]
    start: date
    end: date
    as_of: datetime

    def describe(self) -> dict[str, Any]:
        return {
            **self.spec.describe(),
            "symbols": len(self.symbols),
            "start": self.start.isoformat(),
            "end": self.end.isoformat(),
            "as_of": self.as_of.isoformat(),
        }


@dataclass
class TrainingResult:
    run_id: int  # the stored model's id (read by the job manager)
    model: dict[str, Any]

    def summary(self) -> dict[str, Any]:
        m = self.model
        return {
            "model_id": m["id"],
            "name": m["name"],
            "version": m["version"],
            "status": m["status"],
            "validation_passed": m["validation_passed"],
            "skill": m["evaluation"]["pooled"]["skill"],
            "synthetic_data": m["data"]["synthetic_data"],
        }


def output_label(kind: str, calibrated: bool) -> str:
    if kind == "regression":
        return "point estimate with an empirical out-of-sample 80% interval"
    if calibrated:
        return "calibrated probability"
    return "UNCALIBRATED score: not a probability"


def model_summary(m: MLModel) -> dict[str, Any]:
    pooled = (m.evaluation or {}).get("pooled", {})
    return {
        "id": m.id,
        "name": m.name,
        "version": m.version,
        "target": m.target,
        "kind": m.kind,
        "horizon": m.horizon,
        "algorithm": m.algorithm,
        "feature_set": m.feature_set,
        "status": m.status,
        "calibrated": m.calibrated,
        "calibration_method": m.calibration_method,
        "output": output_label(m.kind, m.calibrated),
        "validation_passed": m.validation_passed,
        "primary_metric": pooled.get("primary_metric"),
        "skill": pooled.get("skill"),
        "synthetic_data": bool((m.data or {}).get("synthetic_data")),
        "trained_as_of": m.trained_as_of,
        "created_by": m.created_by,
        "created_at": m.created_at,
        "approved_by": m.approved_by,
        "promoted_by": m.promoted_by,
        "promoted_at": m.promoted_at,
        "replaces_id": m.replaces_id,
        "retired_at": m.retired_at,
    }


def model_dict(m: MLModel, events: Sequence[Any] = ()) -> dict[str, Any]:
    out = model_summary(m)
    warnings = []
    if out["synthetic_data"]:
        warnings.append(SYNTHETIC_MODEL_WARNING)
    if m.kind == "classification" and not m.calibrated:
        warnings.append("Outputs are uncalibrated scores, not probabilities.")
    if not m.signing_key_persistent:
        warnings.append(
            "Signed with an ephemeral development key: the artifact cannot be loaded after "
            "the process that trained it exits. Set MODEL_SIGNING_KEY."
        )
    out.update(
        spec=m.spec,
        data=m.data,
        evaluation=m.evaluation,
        validation=m.validation,
        final_fit=m.final_fit,
        explain=m.explain,
        library_versions=m.library_versions,
        artifact_sha256=m.artifact_sha256,
        approved_at=m.approved_at,
        approval_reason=m.approval_reason,
        retired_by=m.retired_by,
        retired_reason=m.retired_reason,
        replaces_id=m.replaces_id,
        warnings=warnings,
        events=[
            {
                "action": e.action,
                "from_status": e.from_status,
                "to_status": e.to_status,
                "actor": e.actor,
                "reason": e.reason,
                "details": e.details,
                "ts": e.ts,
            }
            for e in events
        ],
    )
    return out


def comparison_dict(c: MLModelComparison) -> dict[str, Any]:
    return {
        "id": c.id,
        "name": c.name,
        "challenger_id": c.challenger_id,
        "champion_id": c.champion_id,
        "primary_metric": c.primary_metric,
        "challenger_loss": c.challenger_loss,
        "champion_loss": c.champion_loss,
        "baseline_loss": c.baseline_loss,
        "improvement": c.improvement,
        "challenger_better": c.challenger_better,
        "rows": c.rows,
        "folds": c.folds,
        "data": c.data,
        "details": c.details,
        "created_by": c.created_by,
        "created_at": c.created_at,
    }


def _reason(reason: str) -> str:
    reason = (reason or "").strip()
    if not reason:
        raise ValueError("a reason is required")
    if len(reason) > 500:
        raise ValueError("reason must be at most 500 characters")
    return reason


class AIService:
    def __init__(
        self,
        db: Database,
        trading: LoadedTradingConfig,
        clock: Clock,
        calendar: TradingCalendar,
        signing_key: bytes,
        key_persistent: bool,
        *,
        mode: TradingMode | None = None,
    ):
        self.db = db
        self.trading = trading
        self.config = trading.config
        self.ai = trading.config.ai
        self.clock = clock
        self.calendar = calendar
        self._key = signing_key
        self.key_persistent = key_persistent
        self.mode = mode
        self._loaded: dict[int, tuple[str, TrainedModel]] = {}
        self._lock = threading.Lock()

    def reconfigured(self, trading: LoadedTradingConfig) -> AIService:
        return AIService(
            self.db,
            trading,
            self.clock,
            self.calendar,
            self._key,
            self.key_persistent,
            mode=self.mode,
        )

    # -- planning ------------------------------------------------------------------------

    def plan(
        self,
        *,
        target: str,
        algorithm: str,
        start: date,
        end: date,
        horizon: int | None = None,
        symbols: Sequence[str] | None = None,
        params: dict[str, Any] | None = None,
        calibration: str | None = None,
        feature_set: str | None = None,
    ) -> TrainingPlan:
        t = parse_target(target)
        spec = TrainingSpec(
            target=t,
            horizon=horizon if horizon is not None else self.ai.default_horizons.get(t.value, 5),
            algorithm=algorithm,
            feature_set=feature_set or self.ai.feature_set,
            params=dict(params or {}),
            calibration=calibration or self.ai.calibration.method,
            seed=self.ai.seed,
        )
        chosen = list(
            dict.fromkeys(normalize_symbol(s) for s in (symbols or self.config.universe.symbols))
        )
        if len(chosen) > self.ai.max_training_symbols:
            raise ValueError(f"at most {self.ai.max_training_symbols} symbols per model")
        now = self.clock.now()
        if end < start:
            raise ValueError("end must not be before start")
        last = self.calendar.last_completed_session(now)
        if end > last:
            raise ValueError(f"end {end} is after the last completed session {last}")
        wf = self.ai.walk_forward
        need = wf.min_train_sessions + 2 * wf.test_sessions
        have = len(self.calendar.sessions(start, end))
        if have < need:
            raise ValueError(
                f"the range has {have} sessions; walk-forward validation needs at least {need} "
                f"({wf.min_train_sessions} training + 2 test blocks of {wf.test_sessions})"
            )
        return TrainingPlan(spec, chosen, start, end, now)

    # -- data ----------------------------------------------------------------------------

    def _load(
        self,
        symbols: Sequence[str],
        as_of: datetime,
        feature_set: str,
        *,
        start: date | None = None,
        limit: int | None = None,
    ) -> tuple[FeatureStore, dict[str, Any]]:
        """Bars available at ``as_of``: from ``LOOKBACK_BARS`` sessions before ``start``
        (training) or the most recent ``limit`` (prediction)."""
        warm = None
        start_ts = None
        if start is not None:
            warm = start
            for _ in range(LOOKBACK_BARS + 5):
                warm = self.calendar.previous_session(warm)
            start_ts = self.calendar.daily_bar_timestamp(warm)
        tf, adj = self.config.data.default_timeframe, self.config.data.bar_adjustment
        frames: dict[str, pd.DataFrame] = {}
        providers: Counter[str] = Counter()
        with self.db.session() as s:
            instruments, bars = InstrumentRepository(s), BarRepository(s)
            for symbol in symbols:
                inst = instruments.get(symbol)
                if inst is None:
                    continue
                frame = bars.get_frame(inst.id, tf, adj, start=start_ts, as_of=as_of, limit=limit)
                if len(frame) == 0:
                    continue
                frames[symbol] = frame
                first = frame.index[0].to_pydatetime()
                providers.update(bars.provider_counts(inst.id, tf, adj, start=first, as_of=as_of))
        articles: dict[str, ArticleScores] = {}
        article_count = 0
        if frames and any(f in SENTIMENT_FEATURES for f in feature_names(feature_set)):
            first_bar = min(f.index[0] for f in frames.values()).to_pydatetime()
            articles, article_count = self._article_scores(list(frames), first_bar, as_of)
        cfg = self.ai.sentiment
        store = FeatureStore(
            frames,
            feature_set,
            articles=articles,
            lookback_hours=cfg.lookback_hours,
            half_life_hours=cfg.half_life_hours,
        )
        info = {
            "symbols_requested": len(symbols),
            "symbols_with_data": sorted(frames),
            "symbols_without_data": [s for s in symbols if s not in frames],
            "warmup_from": warm.isoformat() if warm else None,
            "bars": int(sum(len(f) for f in frames.values())),
            "timeframe": tf.value,
            "adjustment": adj.value,
            "providers": dict(sorted(providers.items())),
            "synthetic_data": is_synthetic(providers),
            "fingerprint_sha256": data_fingerprint(frames),
            "news_articles": article_count,
        }
        return store, info

    def _article_scores(
        self, symbols: list[str], start: datetime, as_of: datetime
    ) -> tuple[dict[str, ArticleScores], int]:
        lookback = timedelta(hours=self.ai.sentiment.lookback_hours)
        pairs: dict[str, list[tuple[datetime, float]]] = {s: [] for s in symbols}
        with self.db.session() as s:
            rows = NewsQueryRepository(s).for_symbols(symbols, start - lookback, as_of)
        for row in rows:
            local = LEXICON.score(article_text(row.headline, row.summary)).score
            score = combined_score(local, provider_score(row.symbol, row.provider_sentiment))
            pairs[row.symbol].append((row.available_at, score))
        return {sym: ArticleScores.from_pairs(p) for sym, p in pairs.items()}, len(rows)

    # -- training ------------------------------------------------------------------------

    def train(self, plan: TrainingPlan, actor: str) -> TrainingResult:
        with _FIT_LOCK:
            return self._train(plan, actor)

    def _train(self, plan: TrainingPlan, actor: str) -> TrainingResult:
        spec = plan.spec
        store, info = self._load(plan.symbols, plan.as_of, spec.feature_set, start=plan.start)
        if not store.frames:
            raise ValueError("no stored bars for any requested symbol; ingest data first")
        start_ts = self.calendar.daily_bar_timestamp(plan.start)
        end_ts = self.calendar.daily_bar_timestamp(plan.end)
        ds = build_dataset(
            store, spec.target, spec.horizon, as_of=plan.as_of, start=start_ts, end=end_ts
        )
        report = evaluate(ds, spec, self.ai.walk_forward, self.ai.calibration)
        report.pop("oos")
        validation = validate(
            report, spec, synthetic=info["synthetic_data"], cfg=self.ai.validation
        )
        trained, final_info = fit_final(
            ds,
            spec,
            self.ai.calibration,
            self.ai.walk_forward.embargo_sessions,
            residuals=report.get("residual_quantiles"),
        )
        blob, sha, sig = artifacts.dump(trained, self._key)
        explain = {"permutation_importance": report.pop("permutation_importance", {})}
        coef = _linear_coefficients(trained)
        if coef is not None:
            explain["standardized_coefficients"] = coef
        data = {
            **info,
            "start": plan.start.isoformat(),
            "end": plan.end.isoformat(),
            "as_of": plan.as_of.isoformat(),
            "symbols": plan.symbols,
            "dataset": ds.describe(),
        }
        now = self.clock.now()
        with self.db.session() as s:
            repo = ModelRepository(s)
            m = repo.add(
                MLModel(
                    name=spec.name,
                    version=repo.next_version(spec.name),
                    target=spec.target.value,
                    kind=spec.kind,
                    horizon=spec.horizon,
                    algorithm=spec.algorithm,
                    feature_set=spec.feature_set,
                    status="candidate",
                    calibrated=trained.calibrated,
                    calibration_method=trained.calibration_method,
                    spec=json_safe(spec.describe()),
                    data=json_safe(data),
                    evaluation=json_safe(report),
                    validation=json_safe(validation),
                    validation_passed=validation["passed"],
                    final_fit=json_safe(final_info),
                    explain=json_safe(explain),
                    library_versions=trained.library_versions,
                    artifact=blob,
                    artifact_sha256=sha,
                    artifact_signature=sig,
                    signing_key_persistent=self.key_persistent,
                    trained_as_of=plan.as_of,
                    created_by=actor,
                    created_at=now,
                )
            )
            ModelEventRepository(s).add(
                m.id,
                "trained",
                None,
                "candidate",
                actor,
                now,
                details={"validation_passed": validation["passed"]},
            )
            AuditRepository(s).record(
                actor,
                "ai.model_trained",
                now,
                entity_type="ml_model",
                entity_id=m.id,
                details={
                    "name": m.name,
                    "version": m.version,
                    "validation_passed": validation["passed"],
                    "synthetic_data": info["synthetic_data"],
                    "reason": "Train a signed advisory challenger with purged evaluation.",
                },
            )
            out = model_dict(m, ModelEventRepository(s).list(m.id))
        log.info(
            "model trained",
            extra={"model_id": out["id"], "model_name": out["name"], "valid": validation["passed"]},
        )
        return TrainingResult(out["id"], out)

    # -- registry reads --------------------------------------------------------------------

    def list_models(
        self,
        *,
        name: str | None = None,
        status: str | None = None,
        target: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        if status is not None and status not in STATUSES:
            raise ValueError(f"status must be one of {', '.join(STATUSES)}")
        with self.db.session() as s:
            return [
                model_summary(m)
                for m in ModelRepository(s).list(
                    name=name, status=status, target=target, limit=limit, offset=offset
                )
            ]

    def get_model(self, model_id: int) -> dict[str, Any] | None:
        with self.db.session() as s:
            m = ModelRepository(s).get(model_id)
            if m is None:
                return None
            out = model_dict(m, ModelEventRepository(s).list(m.id))
            out["comparisons"] = [
                comparison_dict(c) for c in ComparisonRepository(s).list(model_id)
            ]
            return out

    def production(self) -> list[dict[str, Any]]:
        with self.db.session() as s:
            return [model_summary(m) for m in ModelRepository(s).production_all()]

    # -- registry actions ------------------------------------------------------------------

    def _artifact(self, model_id: int) -> TrainedModel:
        with self.db.session() as s:
            m = ModelRepository(s).get(model_id, with_artifact=True)
            if m is None:
                raise LookupError("model not found")
            blob, sha, sig = m.artifact, m.artifact_sha256, m.artifact_signature
        with self._lock:
            cached = self._loaded.get(model_id)
            if cached is not None and cached[0] == sha:
                return cached[1]
        model = artifacts.load(blob, sha, sig, self._key)
        with self._lock:
            self._loaded[model_id] = (sha, model)
        return model

    def approve(self, model_id: int, actor: str, reason: str) -> dict[str, Any]:
        reason = _reason(reason)
        # The artifact must verify before anyone can approve it.
        self._artifact(model_id)
        now = self.clock.now()
        with self.db.session() as s:
            repo = ModelRepository(s)
            family = repo.get(model_id)
            if family is None:
                raise LookupError("model not found")
            m = next(x for x in repo.lock_family(family.name) if x.id == model_id)
            if m.status != "candidate":
                raise ModelRegistryError(f"only candidates can be approved; model is {m.status}")
            if not m.validation_passed:
                failed = [c["name"] for c in m.validation.get("checks", []) if not c["passed"]]
                raise ModelRegistryError(
                    f"model failed validation ({', '.join(failed)}); it cannot be approved"
                )
            m.status, m.approved_by, m.approved_at, m.approval_reason = (
                "approved",
                actor,
                now,
                reason,
            )
            ModelEventRepository(s).add(
                m.id, "approved", "candidate", "approved", actor, now, reason
            )
            AuditRepository(s).record(
                actor,
                "ai.model_approved",
                now,
                entity_type="ml_model",
                entity_id=m.id,
                details={"name": m.name, "version": m.version, "reason": reason},
            )
            s.flush()
            return model_dict(m, ModelEventRepository(s).list(m.id))

    def compare(self, challenger_id: int, actor: str) -> dict[str, Any]:
        with _FIT_LOCK:
            return self._compare(challenger_id, actor)

    def _compare(self, challenger_id: int, actor: str) -> dict[str, Any]:
        """Evaluate the challenger's and the champion's specifications on the same rows
        and walk-forward folds (the challenger's data, as available when it was trained)."""
        with self.db.session() as s:
            repo = ModelRepository(s)
            challenger = repo.get(challenger_id)
            if challenger is None:
                raise LookupError("model not found")
            if challenger.status not in ("candidate", "approved"):
                raise ModelRegistryError(
                    f"only candidates and approved models can be compared; model is "
                    f"{challenger.status}"
                )
            champion = repo.production(challenger.name)
            c_spec = TrainingSpec.from_dict(challenger.spec)
            k_spec = TrainingSpec.from_dict(champion.spec) if champion else None
            data = dict(challenger.data)
            champion_id = champion.id if champion else None
        start = date.fromisoformat(data["start"])
        end = date.fromisoformat(data["end"])
        as_of = datetime.fromisoformat(data["as_of"])
        symbols = data["symbols"]
        start_ts = self.calendar.daily_bar_timestamp(start)
        end_ts = self.calendar.daily_bar_timestamp(end)

        def dataset(spec: TrainingSpec):
            store, info = self._load(symbols, as_of, spec.feature_set, start=start)
            ds = build_dataset(
                store, spec.target, spec.horizon, as_of=as_of, start=start_ts, end=end_ts
            )
            return ds, info

        c_ds, info = dataset(c_spec)
        notes = []
        if info["fingerprint_sha256"] != data.get("fingerprint_sha256"):
            notes.append(
                "the stored bars differ from those the challenger was trained on (revised or "
                "re-ingested); both models were evaluated on the bars stored now"
            )
        wf, cal = self.ai.walk_forward, self.ai.calibration
        primary = "log_loss" if c_spec.kind == "classification" else "mse"
        details: dict[str, Any] = {"notes": notes}
        if k_spec is not None:
            k_ds = c_ds if k_spec.feature_set == c_spec.feature_set else dataset(k_spec)[0]
            common = c_ds.keys().intersection(k_ds.keys())
            c_ds, k_ds = c_ds.restrict(common), k_ds.restrict(common)
            c_rep = evaluate(c_ds, c_spec, wf, cal, importance=False)
            k_rep = evaluate(k_ds, k_spec, wf, cal, importance=False)
            c_loss = c_rep["pooled"]["model"][primary]
            k_loss = k_rep["pooled"]["model"][primary]
            improvement = 1 - c_loss / k_loss if k_loss > 0 else None
            better = improvement is not None and improvement > self.ai.min_challenger_improvement
            details["champion"] = {
                "pooled": k_rep["pooled"],
                "folds": [_fold_brief(f, primary) for f in k_rep["folds"]],
            }
            rule = (
                f"challenger {primary} must be lower than the champion's by more than "
                f"{self.ai.min_challenger_improvement:.1%}"
            )
        else:
            c_rep = evaluate(c_ds, c_spec, wf, cal, importance=False)
            c_loss, k_loss, improvement = c_rep["pooled"]["model"][primary], None, None
            better = c_rep["pooled"]["skill"] > self.ai.validation.min_skill
            rule = "no champion: the challenger must beat the baseline out of sample"
        details["challenger"] = {
            "pooled": c_rep["pooled"],
            "folds": [_fold_brief(f, primary) for f in c_rep["folds"]],
        }
        details["rule"] = rule
        now = self.clock.now()
        with self.db.session() as s:
            comparison = ComparisonRepository(s).add(
                MLModelComparison(
                    name=c_spec.name,
                    challenger_id=challenger_id,
                    champion_id=champion_id,
                    primary_metric=primary,
                    challenger_loss=float(c_loss),
                    champion_loss=None if k_loss is None else float(k_loss),
                    baseline_loss=float(c_rep["pooled"]["baseline"][primary]),
                    improvement=improvement,
                    challenger_better=bool(better),
                    rows=len(c_ds),
                    folds=c_rep["pooled"]["folds"],
                    data=json_safe(
                        {
                            "start": data["start"],
                            "end": data["end"],
                            "as_of": data["as_of"],
                            "symbols": symbols,
                            "fingerprint_sha256": info["fingerprint_sha256"],
                            "synthetic_data": info["synthetic_data"],
                        }
                    ),
                    details=json_safe(details),
                    created_by=actor,
                    created_at=now,
                )
            )
            status = ModelRepository(s).get(challenger_id).status
            ModelEventRepository(s).add(
                challenger_id,
                "compared",
                status,
                status,
                actor,
                now,
                details={
                    "comparison_id": comparison.id,
                    "champion_id": champion_id,
                    "challenger_better": bool(better),
                },
            )
            AuditRepository(s).record(
                actor,
                "ai.models_compared",
                now,
                entity_type="ml_model",
                entity_id=challenger_id,
                details={
                    "comparison_id": comparison.id,
                    "champion_id": champion_id,
                    "reason": "Compare both specifications on identical purged folds.",
                },
            )
            return comparison_dict(comparison)

    def promote_paper_challenger(self, model_id: int) -> dict[str, Any]:
        self._paper_automation_allowed()
        try:
            return self.promote(
                model_id,
                "system",
                "Opt-in paper challenger cleared real-data, walk-forward, calibration/Brier "
                "margin and no-drift gates against the locked champion.",
                _paper_auto=True,
            )
        except (ModelRegistryError, ModelArtifactError) as exc:
            with self.db.session() as s:
                AuditRepository(s).record(
                    "system",
                    "ai.paper_promotion_refused",
                    self.clock.now(),
                    "ml_model",
                    model_id,
                    {"reason": str(exc)},
                )
            raise

    def _paper_automation_allowed(self) -> None:
        if (
            self.mode is not TradingMode.PAPER
            or not self.ai.auto_promote_in_paper
            or not self.ai.weekly_maintenance_enabled
        ):
            raise ModelRegistryError(
                "Automatic promotion is opt-in and paper-only; live is refused."
            )

    def _paper_promotion_checks(
        self,
        s: Session,
        model: MLModel,
        champion: MLModel | None,
        comparison: MLModelComparison,
    ) -> None:
        if not self.key_persistent or not model.signing_key_persistent:
            raise ModelRegistryError("Automatic paper promotion needs persistent model signing.")
        if champion is None:
            raise ModelRegistryError("A human must establish the first real-data paper champion.")
        if not model.validation_passed or not model.calibrated or model.kind != "classification":
            raise ModelRegistryError(
                "Automatic paper promotion needs a validated calibrated classification model; "
                "regression challengers remain for human review."
            )
        for data, needs_providers in (
            (model.data, True),
            (champion.data, True),
            (comparison.data, False),
        ):
            providers = data.get("providers")
            # Comparison provenance has a data fingerprint, not provider counts.
            if data.get("synthetic_data") is not False or (
                needs_providers and (not providers or is_synthetic(providers))
            ):
                raise ModelRegistryError(
                    "Automatic paper promotion refuses synthetic/unknown data."
                )
            if needs_providers and any(
                provider not in {"alpaca", "polygon", "alpha_vantage", "finnhub"}
                for provider in providers
            ):
                raise ModelRegistryError(
                    "Automatic paper promotion needs recognized market-provider provenance; "
                    "CSV uploads and unknown sources require human review."
                )
        fingerprint = model.data.get("fingerprint_sha256")
        if not fingerprint or comparison.data.get("fingerprint_sha256") != fingerprint:
            raise ModelRegistryError(
                "Comparison data changed after training; human review required."
            )
        if comparison.details.get("notes"):
            raise ModelRegistryError("Comparison has data revision notes; human review required.")
        if comparison.rows < self.ai.validation.min_oos_samples or comparison.folds < 2:
            raise ModelRegistryError("Insufficient purged out-of-sample comparison evidence.")
        if any(
            value is None or value > self.clock.now()
            for value in (
                model.created_at,
                model.trained_as_of,
                comparison.created_at,
                champion.promoted_at,
                champion.created_at,
                champion.trained_as_of,
            )
        ):
            raise ModelRegistryError(
                "Future or missing model provenance cannot authorize promotion."
            )
        for metric in ("ece", "brier"):
            new = (
                comparison.details.get("challenger", {})
                .get("pooled", {})
                .get("model", {})
                .get(metric)
            )
            old = (
                comparison.details.get("champion", {})
                .get("pooled", {})
                .get("model", {})
                .get(metric)
            )
            if (
                not isinstance(new, int | float)
                or not isinstance(old, int | float)
                or isinstance(new, bool)
                or isinstance(old, bool)
                or not math.isfinite(new)
                or not math.isfinite(old)
                or new < 0
                or old <= 0
                or new >= old * (1 - self.ai.paper_promotion_margin)
            ):
                raise ModelRegistryError(
                    f"Challenger {metric} must improve beyond the configured paper margin."
                )
        monitor = PredictionMonitor(self.db, self.trading, self.clock, self.calendar)
        champion_report = monitor.report(champion.id, session=s)[0]
        candidate_report = monitor.report(model.id, session=s)[0]
        if champion_report["resolved"] < self.ai.monitoring.min_observations:
            raise ModelRegistryError(
                "Champion drift evidence is insufficient; human review required."
            )
        if champion_report["drift"] or candidate_report["drift"]:
            raise ModelRegistryError(
                "A model has a drift alert; automatic paper promotion refused."
            )

    def promote(
        self,
        model_id: int,
        actor: str,
        reason: str,
        *,
        _paper_auto: bool = False,
    ) -> dict[str, Any]:
        if _paper_auto:
            self._paper_automation_allowed()
        reason = _reason(reason)
        self._artifact(model_id)
        now = self.clock.now()
        with self.db.session() as s:
            repo = ModelRepository(s)
            first = repo.get(model_id)
            if first is None:
                raise LookupError("model not found")
            family = repo.lock_family(first.name)
            m = next(x for x in family if x.id == model_id)
            if m.status != "approved" and not (_paper_auto and m.status == "candidate"):
                raise ModelRegistryError(
                    f"only approved models can be promoted; model is {m.status}"
                )
            champion = next((x for x in family if x.status == "production"), None)
            champion_id = champion.id if champion else None
            comparison = ComparisonRepository(s).latest(model_id, champion_id)
            against = f"champion {champion_id}" if champion else "the baseline (no champion)"
            if comparison is None:
                raise ModelRegistryError(
                    f"no comparison against {against}; run a champion/challenger comparison first"
                )
            if champion is not None and comparison.created_at < champion.promoted_at:
                raise ModelRegistryError(
                    "the comparison predates the current champion's promotion; compare again"
                )
            if not comparison.challenger_better:
                raise ModelRegistryError(
                    f"the model did not beat {against} in comparison {comparison.id}"
                )
            events = ModelEventRepository(s)
            if _paper_auto:
                self._paper_promotion_checks(s, m, champion, comparison)
                if m.status == "candidate":
                    m.status, m.approved_by, m.approved_at, m.approval_reason = (
                        "approved",
                        actor,
                        now,
                        reason,
                    )
                    events.add(m.id, "approved", "candidate", "approved", actor, now, reason)
                    AuditRepository(s).record(
                        actor,
                        "ai.model_approved",
                        now,
                        "ml_model",
                        m.id,
                        {"reason": reason, "automatic_paper": True},
                    )
            if champion is not None:
                champion.status = "retired"
                champion.retired_by, champion.retired_at = actor, now
                champion.retired_reason = f"replaced by model {m.id}: {reason}"
                events.add(
                    champion.id,
                    "replaced",
                    "production",
                    "retired",
                    actor,
                    now,
                    reason,
                    {"replaced_by": m.id},
                )
                s.flush()  # one production model per family at any time
            m.status, m.promoted_by, m.promoted_at = "production", actor, now
            m.replaces_id = champion_id
            events.add(
                m.id,
                "promoted",
                "approved",
                "production",
                actor,
                now,
                reason,
                {"comparison_id": comparison.id, "replaces": champion_id},
            )
            AuditRepository(s).record(
                actor,
                "ai.model_promoted",
                now,
                entity_type="ml_model",
                entity_id=m.id,
                details={
                    "name": m.name,
                    "version": m.version,
                    "replaces": champion_id,
                    "comparison_id": comparison.id,
                    "reason": reason,
                },
            )
            s.flush()
            return model_dict(m, events.list(m.id))

    def rollback_paper(
        self,
        name: str,
        actor: str,
        reason: str,
        *,
        expected_model_id: int,
    ) -> dict[str, Any]:
        if self.mode is not TradingMode.PAPER:
            raise ModelRegistryError("The paper rollback control refuses live or unknown mode.")
        return self.rollback(name, actor, reason, expected_model_id=expected_model_id)

    def rollback(
        self,
        name: str,
        actor: str,
        reason: str,
        *,
        expected_model_id: int | None = None,
    ) -> dict[str, Any]:
        """Retire the production model of ``name`` and restore the one it replaced."""
        reason = _reason(reason)
        with self.db.session() as s:
            current = ModelRepository(s).production(name)
            if current is None:
                raise ModelRegistryError(f"{name} has no production model")
            current_id, previous_id = current.id, current.replaces_id
            if expected_model_id is not None and current_id != expected_model_id:
                raise ModelRegistryError("The paper champion changed. Reload before rolling back.")
        if previous_id is not None:
            self._artifact(previous_id)  # the model to restore must still load
        now = self.clock.now()
        with self.db.session() as s:
            family = ModelRepository(s).lock_family(name)
            current = next((x for x in family if x.status == "production"), None)
            if current is None or current.id != current_id:
                raise ModelRegistryError(f"the production model of {name} changed; try again")
            previous = next((x for x in family if x.id == previous_id), None)
            if previous is None or previous.status != "retired":
                raise ModelRegistryError(
                    f"model {current.id} replaced no earlier production model that can be "
                    "restored; retire it instead"
                )
            events = ModelEventRepository(s)
            current.status, current.retired_by, current.retired_at = "retired", actor, now
            current.retired_reason = f"rolled back: {reason}"
            events.add(
                current.id,
                "rolled_back",
                "production",
                "retired",
                actor,
                now,
                reason,
                {"restored": previous.id},
            )
            s.flush()
            previous.status, previous.promoted_by, previous.promoted_at = (
                "production",
                actor,
                now,
            )
            previous.retired_by = previous.retired_at = previous.retired_reason = None
            events.add(
                previous.id,
                "restored",
                "retired",
                "production",
                actor,
                now,
                reason,
                {"rolled_back": current.id},
            )
            AuditRepository(s).record(
                actor,
                "ai.model_rolled_back",
                now,
                entity_type="ml_model",
                entity_id=current.id,
                details={"name": name, "restored": previous.id, "reason": reason},
            )
            s.flush()
            return model_dict(previous, events.list(previous.id))

    def retire(self, model_id: int, actor: str, reason: str) -> dict[str, Any]:
        reason = _reason(reason)
        now = self.clock.now()
        with self.db.session() as s:
            repo = ModelRepository(s)
            first = repo.get(model_id)
            if first is None:
                raise LookupError("model not found")
            m = next(x for x in repo.lock_family(first.name) if x.id == model_id)
            if m.status == "retired":
                raise ModelRegistryError("model is already retired")
            before = m.status
            m.status, m.retired_by, m.retired_at, m.retired_reason = "retired", actor, now, reason
            events = ModelEventRepository(s)
            events.add(m.id, "retired", before, "retired", actor, now, reason)
            AuditRepository(s).record(
                actor,
                "ai.model_retired",
                now,
                entity_type="ml_model",
                entity_id=m.id,
                details={"name": m.name, "from": before, "reason": reason},
            )
            s.flush()
            return model_dict(m, events.list(m.id))

    # -- predictions -----------------------------------------------------------------------

    def predict(
        self,
        symbol: str,
        *,
        name: str | None = None,
        model_id: int | None = None,
        as_of: datetime | None = None,
    ) -> dict[str, Any]:
        symbol = normalize_symbol(symbol)
        as_of = as_of or self.clock.now()
        if as_of.tzinfo is None:
            raise ValueError("as_of must be timezone-aware")
        with self.db.session() as s:
            repo = ModelRepository(s)
            if model_id is not None:
                m = repo.get(model_id)
                if m is None:
                    raise LookupError("model not found")
            else:
                if not name:
                    raise ValueError("give a model family name (e.g. direction-5d) or a model id")
                m = repo.production(name)
                if m is None:
                    raise LookupError(f"{name} has no production model")
            summary = model_summary(m)
            explain = dict(m.explain or {})
        trained = self._artifact(summary["id"])
        store, info = self._load([symbol], as_of, summary["feature_set"], limit=LOOKBACK_BARS)
        row = store.latest(symbol, as_of)
        if row is None:
            raise ValueError(
                f"not enough stored bars for {symbol} at {as_of.isoformat()} "
                f"(features need {LOOKBACK_BARS} bars)"
            )
        X = pd.DataFrame([row[list(trained.features)]], columns=list(trained.features))
        out = trained.predict(X)
        bar_ts = pd.Timestamp(row.name).to_pydatetime()
        expected = self.calendar.last_completed_session(as_of)
        stale = bar_ts < self.calendar.daily_bar_timestamp(expected)
        warnings = []
        if summary["status"] != "production":
            warnings.append(
                f"model {summary['id']} is {summary['status']}, not in production: "
                "not approved for use"
            )
        if summary["synthetic_data"] or info["synthetic_data"]:
            warnings.append(SYNTHETIC_MODEL_WARNING)
        if stale:
            warnings.append(
                f"the latest stored bar ({bar_ts.isoformat()}) is older than the last completed "
                f"session ({expected.isoformat()}): the prediction is stale"
            )
        result: dict[str, Any] = {
            "symbol": symbol,
            "as_of": as_of,
            "bar_ts": bar_ts,
            "model": summary,
            "target": summary["target"],
            "horizon": summary["horizon"],
            "meaning": _meaning(summary["target"], summary["horizon"]),
            "output": output_label(summary["kind"], trained.calibrated),
            "calibrated": trained.calibrated if summary["kind"] == "classification" else None,
            "stale": bool(stale),
            "warnings": warnings,
            "disclaimer": DISCLAIMER,
        }
        value = float(out["value"][0])
        if summary["kind"] == "classification":
            result["probability"] = value if trained.calibrated else None
            result["score"] = value
        elif summary["target"] == Target.VOLATILITY.value:
            # The model predicts log volatility; report daily volatility.
            result["value"] = float(np.exp(value))
            result["interval_80"] = [float(np.exp(out["q10"][0])), float(np.exp(out["q90"][0]))]
        else:
            result["value"] = value
            result["interval_80"] = [float(out["q10"][0]), float(out["q90"][0])]
        result["features"] = {
            name: {"value": float(row[name]), "description": DESCRIPTIONS.get(name, "")}
            for name in trained.features
        }
        contributions = trained.estimator.contributions(X)
        if contributions:
            top = sorted(contributions.items(), key=lambda kv: -abs(kv[1]))[:5]
            result["explanation"] = {
                "method": "linear contribution (coefficient x standardized value)",
                "top": [{"feature": k, "contribution": v} for k, v in top],
            }
        else:
            importance = explain.get("permutation_importance") or {}
            result["explanation"] = {
                "method": "global out-of-sample permutation importance (last training fold)",
                "top": [{"feature": k, "importance": v} for k, v in list(importance.items())[:5]],
            }
        return json_safe(result)

    # -- multi-horizon suite -----------------------------------------------------------

    def plan_suite(
        self,
        *,
        start: date,
        end: date,
        symbols: Sequence[str] | None = None,
        algorithm: str | None = None,
    ) -> list[TrainingPlan]:
        """One training plan per (target, horizon) of ``ai.horizon_suite``."""
        suite = self.ai.horizon_suite
        algo = algorithm or suite.algorithm
        return [
            self.plan(
                target=target, algorithm=algo, start=start, end=end, horizon=h, symbols=symbols
            )
            for h in suite.horizons
            for target in suite.targets
        ]

    def forecast(self, symbol: str, as_of: datetime | None = None) -> dict[str, Any]:
        """Multi-horizon forecast from the production models of the suite.

        Missing or stale models are reported as missing; nothing is estimated in
        their place."""
        as_of = as_of or self.clock.now()
        suite = self.ai.horizon_suite
        horizons: list[HorizonForecast] = []
        errors: dict[str, str] = {}
        features: dict[str, float] = {}
        explanations: dict[str, Any] = {}
        for h in suite.horizons:
            preds: dict[str, dict[str, Any] | None] = {}
            for target in suite.targets:
                try:
                    prediction = self.predict(symbol, name=family(target, h), as_of=as_of)
                    model = prediction.get("model") or {}
                    if (
                        model.get("status") != "production"
                        or not model.get("validation_passed")
                        or any(
                            model.get(key) is None or model[key] > as_of
                            for key in ("created_at", "trained_as_of", "promoted_at")
                        )
                    ):
                        raise ModelRegistryError(
                            "model was not validated and in production at the decision time"
                        )
                    preds[target] = prediction
                    explanations[family(target, h)] = prediction.get("explanation")
                    for name, f in (preds[target] or {}).get("features", {}).items():
                        features.setdefault(name, f["value"])
                except LookupError:
                    preds[target] = None
                except (ValueError, ModelRegistryError, artifacts.ModelArtifactError) as exc:
                    preds[target] = None
                    errors[family(target, h)] = str(exc)
            horizons.append(combine(h, preds))
        best = best_horizon(horizons)
        return json_safe(
            {
                "symbol": normalize_symbol(symbol),
                "as_of": as_of,
                "horizons": [f.to_dict() for f in horizons],
                "best_horizon": best.horizon if best is not None else None,
                "available": any(f.model_ids for f in horizons),
                # Model inputs at the decision bar (logged with predictions for drift checks).
                "features": features,
                "explanations": explanations,
                "errors": errors,
                "disclaimer": DISCLAIMER,
            }
        )


def _meaning(target: str, horizon: int) -> str:
    sessions = "1 session" if horizon == 1 else f"{horizon} sessions"
    return TARGETS[Target(target)].output.replace("h sessions", sessions)


def _fold_brief(fold: dict[str, Any], primary: str) -> dict[str, Any]:
    return {
        "index": fold["index"],
        "test_start": fold["test_start"],
        "test_end": fold["test_end"],
        "test_rows": fold["test_rows"],
        "model": fold["model"][primary],
        "baseline": fold["baseline"][primary],
    }


def _linear_coefficients(model: TrainedModel) -> dict[str, float] | None:
    pipe = getattr(model.estimator, "pipe", None)
    if pipe is None:
        return None
    coef = np.ravel(pipe[1].coef_)
    return {n: float(c) for n, c in zip(model.features, coef, strict=True)}
