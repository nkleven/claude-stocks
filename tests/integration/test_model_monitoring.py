"""Continuous model evaluation: label resolution, live metrics, drift. SYNTHETIC data."""

from __future__ import annotations

from datetime import timedelta

import numpy as np
import pytest

from backend.ai.monitoring import PredictionMonitor, psi
from backend.core.clock import FixedClock
from backend.database.models import MLModel, PredictionLog
from tests.fixtures import frame_from_closes, start_for, store_frame
from tests.fixtures.trading import LAST_SESSION, NOW


class Recorder:
    def __init__(self):
        self.events = []

    def emit(self, kind, title, body, **kw):
        self.events.append((kind.value, title, kw.get("dedup_key")))


def _model(db, *, target="direction", kind="classification", horizon=2):
    with db.session() as s:
        m = MLModel(
            name=f"{target}_{horizon}",
            version=1,
            target=target,
            kind=kind,
            horizon=horizon,
            algorithm="xgboost",
            feature_set="v1",
            status="production",
            calibrated=True,
            spec={},
            data={"synthetic_data": True},
            evaluation={
                "pooled": {
                    "model": {"log_loss": 0.68, "ece": 0.02},
                    "baseline": {"log_loss": 0.69, "mse": 1.0},
                }
            },
            validation={},
            validation_passed=True,
            artifact=b"x",
            artifact_sha256="0" * 64,
            artifact_signature="0" * 64,
            signing_key_persistent=True,
            trained_as_of=NOW,
            created_by="test",
            created_at=NOW,
            approved_by="admin",
            approved_at=NOW,
            promoted_by="admin",
            promoted_at=NOW,
        )
        s.add(m)
        s.flush()
        return m.id


def _log(
    db, model_id, *, symbol, bar_ts, value, due, actual=None, features=None, target="direction"
):
    with db.session() as s:
        s.add(
            PredictionLog(
                model_id=model_id,
                model_name="m",
                target=target,
                kind="classification",
                horizon=2,
                symbol=symbol,
                bar_ts=bar_ts,
                value=value,
                calibrated=True,
                features=features or {},
                label_due=due,
                actual=actual,
                created_at=NOW,
            )
        )


@pytest.fixture
def monitor(db, calendar, loaded):
    events = Recorder()
    mon = PredictionMonitor(db, loaded, FixedClock(NOW), calendar, events=events)
    mon.recorder = events
    return mon


def test_psi_is_small_for_the_same_distribution_and_large_for_a_shift():
    rng = np.random.default_rng(0)
    a, b = rng.normal(0, 1, 2000), rng.normal(0, 1, 2000)
    assert psi(a, b) < 0.05
    assert psi(a, rng.normal(1.5, 1, 2000)) > 0.25
    assert psi(a[:3], b) is None  # too few observations: no number


def test_labels_resolve_with_the_training_label_function(db, calendar, monitor):
    n = 60
    closes = 100 * np.exp(np.linspace(0, 0.3, n))  # rising: every direction label is 1
    store_frame(
        db,
        "AAA",
        frame_from_closes(closes, calendar, start=start_for(calendar, LAST_SESSION, n)),
        NOW,
    )
    mid = calendar.previous_session(LAST_SESSION)
    for _ in range(8):
        mid = calendar.previous_session(mid)
    mid_ts = calendar.daily_bar_timestamp(mid)
    due = calendar.next_session(calendar.next_session(mid))
    model_id = _model(db)
    _log(db, model_id, symbol="AAA", bar_ts=mid_ts, value=0.6, due=due)
    # Label not complete yet (due after the last completed session): stays open.
    _log(
        db,
        model_id,
        symbol="AAA",
        bar_ts=calendar.daily_bar_timestamp(LAST_SESSION),
        value=0.6,
        due=calendar.next_session(calendar.next_session(LAST_SESSION)),
    )
    # No bars at all: stays open rather than guessed.
    _log(db, model_id, symbol="ZZZ", bar_ts=mid_ts, value=0.6, due=due)
    out = monitor.resolve()
    assert out == {"resolved": 1, "pending": 1, "through_session": LAST_SESSION.isoformat()}
    with db.session() as s:
        actual = {(r.symbol, r.bar_ts): r.actual for r in s.query(PredictionLog)}
    assert actual[("AAA", mid_ts)] == 1.0
    assert actual[("ZZZ", mid_ts)] is None


def test_drift_is_reported_and_notified_but_changes_nothing(db, calendar, monitor):
    model_id = _model(db)
    base = calendar.daily_bar_timestamp(LAST_SESSION)
    rng = np.random.default_rng(1)
    for i in range(60):
        _log(
            db,
            model_id,
            symbol=f"S{i:02d}",
            bar_ts=base - timedelta(days=i),
            value=0.9,  # confident
            due=LAST_SESSION,
            actual=float(i % 2),  # right half the time: overconfident
            features={"rsi": float(rng.normal(30 if i < 30 else 70, 5))},
        )
    (report,) = monitor.report()
    kinds = {d["kind"] for d in report["drift"]}
    assert {"performance", "calibration", "feature"} <= kinds
    assert report["live"]["accuracy"] == pytest.approx(0.5)
    assert report["by_regime"]["not_recorded"]["n"] == 60
    out = monitor.run()
    assert out["drifting"] == [model_id]
    assert monitor.recorder.events[0][0] == "model_drift"
    with db.session() as s:
        assert s.get(MLModel, model_id).status == "production"  # no automatic action


def test_too_few_observations_give_no_verdict(db, calendar, monitor):
    model_id = _model(db)
    _log(
        db,
        model_id,
        symbol="A",
        bar_ts=calendar.daily_bar_timestamp(LAST_SESSION),
        value=0.9,
        due=LAST_SESSION,
        actual=0.0,
    )
    (report,) = monitor.report()
    assert report["drift"] == [] and "need 50" in report["note"]
