"""Feature store, labels and purged splits: point-in-time correctness.

Leakage tests:

* shuffled-future: permuting every row after *t* must leave features at or
  before *t* unchanged (features are causal);
* timestamp-shift: delaying a bar's ``available_at`` past the decision time must
  remove it (and every label that needs it) from what the decision sees.

SYNTHETIC DATA ONLY (random walks from tests.fixtures).
"""

from __future__ import annotations

from datetime import timedelta

import numpy as np
import pandas as pd
import pytest

from backend.ai.features import (
    DESCRIPTIONS,
    FEATURE_SETS,
    LOOKBACK_BARS,
    TECHNICAL_FEATURES,
    ArticleScores,
    FeatureStore,
    feature_names,
    sentiment_features,
    symbol_features,
    technical_features,
)
from backend.ai.labels import TREND_LOOKBACK, Target, check_horizon, make_labels, parse_target
from backend.ai.splits import Positions, calibration_split, walk_forward_folds
from backend.ai.training import build_dataset
from tests.fixtures import random_walk_frame


@pytest.fixture
def bars(calendar):
    return random_walk_frame(calendar, 300, seed=11)


def test_feature_sets_are_documented():
    assert set(FEATURE_SETS) == {"tech-v1", "tech-sent-v1"}
    for names in FEATURE_SETS.values():
        assert all(n in DESCRIPTIONS for n in names)
    with pytest.raises(ValueError, match="unknown feature set"):
        feature_names("magic-v9")


def test_reference_values(bars):
    f = technical_features(bars)
    assert list(f.columns) == list(TECHNICAL_FEATURES)
    c = bars["close"].to_numpy()
    r = np.diff(np.log(c))
    t = 200
    assert f["ret_5"].iloc[t] == pytest.approx(np.log(c[t] / c[t - 5]))
    assert f["ret_60"].iloc[t] == pytest.approx(np.log(c[t] / c[t - 60]))
    assert f["vol_20"].iloc[t] == pytest.approx(np.std(r[t - 20 : t], ddof=1))
    assert f["dist_sma_50"].iloc[t] == pytest.approx(c[t] / c[t - 49 : t + 1].mean() - 1)
    assert f["drawdown_60"].iloc[t] == pytest.approx(c[t] / c[t - 59 : t + 1].max() - 1)
    gains = np.clip(r[t - 14 : t], 0, None).mean()
    losses = np.clip(-r[t - 14 : t], 0, None).mean()
    assert f["rsi_14"].iloc[t] == pytest.approx((gains - losses) / (gains + losses))
    hi, lo = bars["high"].iloc[t], bars["low"].iloc[t]
    assert f["close_location"].iloc[t] == pytest.approx((c[t] - lo) / (hi - lo) - 0.5)
    assert f["up_frac_10"].iloc[t] == pytest.approx(np.mean(r[t - 10 : t] > 0))
    # Warm-up: nothing before the longest window is complete, everything after is.
    complete = f.notna().all(axis=1).to_numpy()
    assert not complete[: LOOKBACK_BARS - 1].any() and complete[LOOKBACK_BARS - 1 :].all()


def test_flat_prices_do_not_divide_by_zero(calendar):
    from tests.fixtures import frame_from_closes

    f = technical_features(frame_from_closes([50.0] * 80, calendar, spread=0.0))
    last = f.iloc[-1]
    assert last["rsi_14"] == 0 and last["close_location"] == 0
    assert last["volume_z_20"] == 0 and last["vol_20"] == 0
    assert np.isnan(last["vol_ratio_10_60"])  # undefined, and the row is then dropped


@pytest.mark.parametrize("t", [70, 150, 298])
def test_shuffled_future_does_not_change_features(bars, t):
    """Leakage test: permute every bar after t; features up to t must not move."""
    full = technical_features(bars)
    rng = np.random.default_rng(t)
    future = bars.iloc[t + 1 :]
    shuffled = future.iloc[rng.permutation(len(future))]
    shuffled.index = future.index  # keep timestamps ascending, scramble the values
    altered = pd.concat([bars.iloc[: t + 1], shuffled])
    pd.testing.assert_frame_equal(technical_features(altered).iloc[: t + 1], full.iloc[: t + 1])
    if t < 298:
        assert not technical_features(altered).iloc[t + 2 :].equals(full.iloc[t + 2 :])


def test_features_do_not_depend_on_where_history_starts(bars):
    """Training (full history) and prediction (last LOOKBACK_BARS bars) agree."""
    full = technical_features(bars)
    for end in (LOOKBACK_BARS, 120, len(bars)):
        window = technical_features(bars.iloc[end - LOOKBACK_BARS : end])
        pd.testing.assert_series_equal(window.iloc[-1], full.iloc[end - 1])


def test_feature_store_latest_matches_the_panel(bars, calendar):
    store = FeatureStore({"AAA": bars}, "tech-v1")
    panel = store.symbol("AAA")
    as_of = bars["available_at"].iloc[200]
    row = store.latest("AAA", as_of)
    pd.testing.assert_series_equal(row, panel.iloc[200], check_names=False)
    # Not enough history -> no row at all, never a partial one.
    early = bars["available_at"].iloc[LOOKBACK_BARS - 2]
    assert store.latest("AAA", early) is None
    assert store.latest("ZZZ", as_of) is None
    assert store.symbol("ZZZ").empty


def test_timestamp_shift_hides_bars_until_available(bars):
    """Leakage test: a bar whose ``available_at`` is shifted past the decision time
    disappears from features, the latest row and the training labels."""
    as_of = bars["available_at"].iloc[250]
    shifted = bars.copy()
    late = shifted.index[250]
    shifted.loc[late, "available_at"] = as_of + timedelta(hours=1)
    store = FeatureStore({"AAA": shifted}, "tech-v1")
    assert late not in store.symbol("AAA", as_of).index
    assert store.latest("AAA", as_of).name == shifted.index[249]
    ds = build_dataset(store, Target.DIRECTION, 5, as_of=as_of)
    # Every label in the dataset was complete and known at the decision time.
    assert (ds.frame["label_available_at"] <= as_of).all()
    assert ds.frame["label_end"].max() < late
    # Without the shift the bar is used.
    plain = FeatureStore({"AAA": bars}, "tech-v1")
    assert plain.latest("AAA", as_of).name == late
    assert build_dataset(plain, Target.DIRECTION, 5, as_of=as_of).frame["label_end"].max() == late


def test_sentiment_features_respect_availability_and_decay():
    t0 = pd.Timestamp("2024-03-01 21:00", tz="UTC")
    known_at = pd.DatetimeIndex([t0, t0 + pd.Timedelta(hours=24)])
    articles = ArticleScores.from_pairs(
        [
            (t0 - pd.Timedelta(hours=80), 1.0),  # outside the 72h lookback at t0
            (t0 - pd.Timedelta(hours=24), 1.0),
            (t0, -1.0),  # available exactly at t0: included
            (t0 + pd.Timedelta(minutes=1), 0.5),  # after t0: only for the second row
        ]
    )
    out = sentiment_features(known_at, articles, lookback_hours=72, half_life_hours=24)
    w_old, w_now = 0.5, 1.0
    assert out["sent_score"].iloc[0] == pytest.approx((w_old * 1 - w_now) / (w_old + w_now))
    assert out["sent_count"].iloc[0] == pytest.approx(np.log1p(2))
    assert out["sent_count"].iloc[1] == pytest.approx(np.log1p(3))
    empty = sentiment_features(
        known_at, ArticleScores.empty(), lookback_hours=72, half_life_hours=24
    )
    assert (empty["sent_score"] == 0).all() and (empty["sent_count"] == 0).all()


def test_sentiment_feature_shuffled_future(bars):
    """Adding or scrambling articles published after a bar never changes that bar's row."""
    times = pd.DatetimeIndex(bars["available_at"])
    rng = np.random.default_rng(3)
    pairs = [(ts - pd.Timedelta(hours=3), float(rng.uniform(-1, 1))) for ts in times[::3]]
    cut = times[150]
    before = [p for p in pairs if p[0] <= cut]
    after = [(ts, float(rng.uniform(-1, 1))) for ts in times[151:]]
    a = symbol_features(bars, "tech-sent-v1", articles=ArticleScores.from_pairs(before))
    b = symbol_features(bars, "tech-sent-v1", articles=ArticleScores.from_pairs(before + after))
    pd.testing.assert_frame_equal(a.iloc[:151], b.iloc[:151])
    assert list(a.columns) == ["available_at", *FEATURE_SETS["tech-sent-v1"]]


# -- labels -----------------------------------------------------------------------------


def test_direction_labels_trade_at_the_next_open(bars):
    h = 5
    lab = make_labels(bars, Target.DIRECTION, h)
    o, c = bars["open"].to_numpy(), bars["close"].to_numpy()
    for t in (0, 100, len(bars) - h - 1):
        assert lab["y"].iloc[t] == float(c[t + h] > o[t + 1])
        assert lab["label_end"].iloc[t] == bars.index[t + h]
        assert lab["label_available_at"].iloc[t] == bars["available_at"].iloc[t + h]
    assert lab["y"].iloc[-h:].isna().all() and lab["label_end"].iloc[-h:].isna().all()


def test_label_uses_only_its_own_window(bars):
    """The label at t depends on bars t+1..t+h only (plus the trailing window for
    trend/momentum): changing anything later leaves it unchanged."""
    t, h = 100, 5
    altered = bars.copy()
    altered.iloc[t + h + 1 :, :4] *= 1.7
    for target in Target:
        a = make_labels(bars, target, h)["y"].iloc[: t + 1]
        b = make_labels(altered, target, h)["y"].iloc[: t + 1]
        pd.testing.assert_series_equal(a, b)


def test_regression_and_trend_labels(bars):
    h = 10
    c, o = bars["close"].to_numpy(), bars["open"].to_numpy()
    r = np.diff(np.log(c))
    t = 120
    vol = make_labels(bars, Target.VOLATILITY, h)["y"].iloc[t]
    assert vol == pytest.approx(np.log(np.std(r[t : t + h], ddof=1)))
    move = np.log(c[t + h] / o[t + 1])
    trend = make_labels(bars, Target.TREND, h)["y"].iloc[t]
    past = np.log(c[t] / c[t - TREND_LOOKBACK])
    assert trend == float(np.sign(past) * move > 0)
    mom = make_labels(bars, Target.MOMENTUM, h)["y"].iloc[t]
    trailing = np.std(r[t - TREND_LOOKBACK : t], ddof=1)
    assert mom == pytest.approx(move / (trailing * np.sqrt(h)))
    # The first rows have no trailing window: no trend/momentum label.
    assert make_labels(bars, Target.TREND, h)["y"].iloc[:TREND_LOOKBACK].isna().all()


def test_target_validation():
    assert parse_target("trend") is Target.TREND
    with pytest.raises(ValueError, match="unknown target"):
        parse_target("profit")
    with pytest.raises(ValueError, match="between 2 and 126"):
        check_horizon(Target.VOLATILITY, 1)
    with pytest.raises(ValueError, match="between 1 and 126"):
        check_horizon(Target.DIRECTION, 0)
    check_horizon(Target.DIRECTION, 1)


# -- purged walk-forward splits -------------------------------------------------------------


def _positions(n_sessions: int, symbols: int, horizon: int) -> Positions:
    times = np.repeat(np.arange(n_sessions), symbols)
    return Positions.build(times, times + horizon)


@pytest.mark.parametrize(("horizon", "embargo"), [(1, 0), (5, 0), (5, 3), (20, 5)])
def test_folds_are_purged_and_embargoed(horizon, embargo):
    pos = _positions(600, 3, horizon)
    folds = walk_forward_folds(
        pos, n_splits=5, min_train_sessions=250, test_sessions=60, embargo=embargo
    )
    assert len(folds) == 5
    for k, f in enumerate(folds):
        a, b = f.test_start, f.test_end
        assert (b - a) == 60 and (k == 0 or a == folds[k - 1].test_end)
        assert set(pos.time[f.test]) == set(range(a, b))
        # No training label reaches into the test block or the embargo before it.
        assert pos.end[f.train].max() < a - embargo
        assert pos.time[f.train].max() < a
        assert f.purged == 3 * (horizon + embargo)
    assert folds[-1].test_end == 600


def test_label_ends_between_sessions_are_purged_conservatively():
    # Decision times 0, 10, 20, ... ; labels end 5 units later (between sessions).
    times = np.arange(0, 1000, 10)
    pos = Positions.build(times, times + 5)
    assert (pos.end == pos.time + 1).all()  # rounded up to the next session
    with pytest.raises(ValueError, match="after its decision time"):
        Positions.build(times, times)


def test_too_little_data_for_two_folds():
    pos = _positions(300, 1, 1)
    with pytest.raises(ValueError, match="at least 370 sessions"):
        walk_forward_folds(pos, n_splits=5, min_train_sessions=250, test_sessions=60, embargo=0)
    # Enough for two but not five: two folds.
    pos = _positions(380, 1, 1)
    folds = walk_forward_folds(pos, n_splits=5, min_train_sessions=250, test_sessions=60, embargo=0)
    assert len(folds) == 2


def test_calibration_holdout_is_later_and_purged():
    pos = _positions(500, 2, 5)
    train = np.arange(len(pos.time))[pos.time < 400]
    fit, holdout = calibration_split(pos, train, 0.2, embargo=2)
    assert pos.time[holdout].min() == 320 and pos.time[holdout].max() == 399
    assert pos.end[fit].max() < 320 - 2
    assert len(np.intersect1d(fit, holdout)) == 0
    empty = np.array([], dtype=int)
    assert all(len(x) == 0 for x in calibration_split(pos, empty, 0.2, 0))
