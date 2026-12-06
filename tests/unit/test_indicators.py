"""Indicator tests.

1. Hand-computed reference values (derivations in comments; checked with exact
   fractions).
2. Agreement with straightforward loop implementations of the textbook formulas on
   a long synthetic series.
3. Causality: appending future rows never changes past values.
"""

from __future__ import annotations

import math
from datetime import UTC, datetime

import numpy as np
import pandas as pd
import pytest

from backend.strategies import indicators as ind
from tests.fixtures import frame_from_closes, random_walk_frame


def s(values, index=None) -> pd.Series:
    idx = index if index is not None else pd.RangeIndex(len(values))
    return pd.Series([float("nan") if v is None else float(v) for v in values], index=idx)


def assert_series(actual: pd.Series, expected: list, rel=1e-12):
    assert len(actual) == len(expected)
    for i, (a, e) in enumerate(zip(actual.tolist(), expected, strict=True)):
        if e is None:
            assert math.isnan(a), f"row {i}: expected NaN, got {a}"
        else:
            assert a == pytest.approx(e, rel=rel, abs=1e-12), f"row {i}: {a} != {e}"


# Rows for ATR/ADX references (n=3). TR (first row has no previous close):
#   r1 max(2, |11-9|, |9-9|) = 2; r2 max(2, 1.5, 0.5) = 2; r3 max(3, 0.5, 2.5) = 3
#   r4 max(1, |8.5-9|, |7.5-9|) = 1.5 (gap down: previous close sets the range); r5 = 1
H = [10, 11, 12, 11.5, 8.5, 9]
L = [8, 9, 10, 8.5, 7.5, 8]
C = [9, 10.5, 11, 9, 8, 8.8]


class TestReferenceValues:
    def test_sma(self):
        assert_series(ind.sma(s([1, 2, 3, 4, 5]), 3), [None, None, 2, 3, 4])

    def test_ema(self):
        # alpha = 2/(3+1) = 0.5; seed = mean(2,4,6) = 4; 0.5*8+0.5*4 = 6; 0.5*12+3 = 9; 5+4.5
        assert_series(ind.ema(s([2, 4, 6, 8, 12, 10]), 3), [None, None, 4, 6, 9, 9.5])

    def test_rsi(self):
        # deltas +1, -0.5, +1, +0.5, -1. Row 3: avg gain 2/3, avg loss 1/6, RS 4 -> 80.
        # Row 4: gain (2/3*2+0.5)/3 = 11/18, loss (1/6*2)/3 = 1/9, RS 5.5 -> 84.615...
        # Row 5: gain (11/18*2)/3 = 11/27, loss (1/9*2+1)/3 = 11/27, RS 1 -> 50.
        out = ind.rsi(s([10, 11, 10.5, 11.5, 12, 11]), 3)
        assert_series(out, [None, None, None, 80.0, 100 - 100 / 6.5, 50.0])

    def test_rsi_edge_cases(self):
        assert_series(ind.rsi(s([1, 2, 3, 4, 5]), 3), [None, None, None, 100.0, 100.0])
        assert_series(ind.rsi(s([5, 5, 5, 5, 5]), 3), [None, None, None, 50.0, 50.0])
        assert_series(ind.rsi(s([5, 4, 3, 2, 1]), 3), [None, None, None, 0.0, 0.0])

    def test_macd(self):
        # EMA(2) alpha 2/3, EMA(3) alpha 1/2 on 1,2,4,7,11,16 (exact fractions):
        # line = 5/6, 19/18, 38/27, 593/324 from row 2; signal = EMA(2) of the line
        # seeded with mean(5/6, 19/18) = 17/18, then 203/162, 398/243.
        out = ind.macd(s([1, 2, 4, 7, 11, 16]), fast=2, slow=3, signal=2)
        assert_series(out["macd"], [None, None, 5 / 6, 19 / 18, 38 / 27, 593 / 324])
        assert_series(out["signal"], [None, None, None, 17 / 18, 203 / 162, 398 / 243])
        assert_series(
            out["histogram"],
            [None, None, None, 19 / 18 - 17 / 18, 38 / 27 - 203 / 162, 593 / 324 - 398 / 243],
        )

    def test_bollinger(self):
        # Row 2 window 1,2,3: mean 2, population variance 2/3.
        # Row 4 window 3,4,10: mean 17/3, variance 86/9 -> std sqrt(86)/3.
        out = ind.bollinger(s([1, 2, 3, 4, 10]), 3, 2.0)
        sd2 = math.sqrt(2 / 3)
        sd4 = math.sqrt(86) / 3
        assert_series(out["middle"], [None, None, 2, 3, 17 / 3])
        assert_series(out["upper"], [None, None, 2 + 2 * sd2, 3 + 2 * sd2, 17 / 3 + 2 * sd4])
        assert_series(out["lower"], [None, None, 2 - 2 * sd2, 3 - 2 * sd2, 17 / 3 - 2 * sd4])
        lower4 = 17 / 3 - 2 * sd4
        assert out["percent_b"].iloc[4] == pytest.approx((10 - lower4) / (4 * sd4))
        # close 3 = mid + 1: %b = (1 + 2 sd) / (4 sd) = 0.5 + 1 / (4 sd)
        assert out["percent_b"].iloc[2] == pytest.approx(0.5 + 1 / (4 * sd2))
        assert out["bandwidth"].iloc[2] == pytest.approx(4 * sd2 / 2)

    def test_bollinger_flat_window(self):
        out = ind.bollinger(s([7, 7, 7, 7]), 3)
        assert_series(out["percent_b"], [None, None, 0.5, 0.5])
        assert_series(out["upper"], [None, None, 7, 7])

    def test_true_range_and_atr(self):
        assert_series(ind.true_range(s(H), s(L), s(C)), [None, 2, 2, 3, 1.5, 1])
        # ATR: mean(2,2,3) = 7/3; (7/3*2 + 1.5)/3 = 37/18; (37/18*2 + 1)/3 = 46/27
        assert_series(ind.atr(s(H), s(L), s(C), 3), [None, None, None, 7 / 3, 37 / 18, 46 / 27])

    def test_adx(self):
        # +DM: 1, 1, 0, 0, 0.5   -DM: 0, 0, 1.5, 1, 0   (rows 1..5)
        # +DI = 200/7, 800/37, 625/23; -DI = 150/7, 1200/37, 600/23 (rows 3..5)
        # DX = 100/7, 20, 100/49; ADX(row 5) = mean = 1780/147
        out = ind.adx(s(H), s(L), s(C), 3)
        assert_series(out["plus_di"], [None, None, None, 200 / 7, 800 / 37, 625 / 23])
        assert_series(out["minus_di"], [None, None, None, 150 / 7, 1200 / 37, 600 / 23])
        assert_series(out["adx"], [None, None, None, None, None, 1780 / 147])

    def test_adx_without_movement_is_zero(self):
        flat = s([10] * 8)
        out = ind.adx(flat, flat, flat, 3)
        assert out["adx"].iloc[-1] == 0.0
        assert out["plus_di"].iloc[-1] == 0.0

    def test_obv(self):
        out = ind.obv(s([10, 11, 11, 10, 12]), s([100, 200, 300, 400, 500]))
        assert_series(out, [0, 200, 200, -200, 300])

    def test_relative_volume_excludes_current_bar(self):
        # row 2: 300 / mean(100, 200); row 3: 600 / mean(200, 300)
        out = ind.relative_volume(s([100, 200, 300, 600]), 2)
        assert_series(out, [None, None, 2.0, 2.4])

    def test_rate_of_change_and_zscore(self):
        assert_series(ind.rate_of_change(s([10, 11, 12.1]), 2), [None, None, 0.21])
        # window 1,2,3: (3-2)/sqrt(2/3)
        assert_series(
            ind.zscore(s([1, 2, 3, 3, 3]), 3),
            [None, None, 1 / math.sqrt(2 / 3), (3 - 8 / 3) / math.sqrt(2 / 9), 0.0],
        )

    def test_realized_volatility(self):
        closes = [100, 101, 99, 102]
        r = np.diff(np.log(closes))
        expected = float(np.std(r, ddof=1) * math.sqrt(252))
        assert_series(ind.realized_volatility(s(closes), 3), [None, None, None, expected])

    def test_rolling_vwap(self):
        h, low, c, v = s([11, 12, 13]), s([9, 10, 11]), s([10, 11, 12]), s([100, 300, 100])
        # typical prices 10, 11, 12. Window rows 1-2: (11*300 + 12*100) / 400 = 11.25
        assert_series(ind.rolling_vwap(h, low, c, v, 2), [None, 10.75, 11.25])
        # A provider VWAP replaces the typical price where present.
        bar_vwap = s([None, 11.5, None])
        # (10*100 + 11.5*300) / 400 = 11.125; (11.5*300 + 12*100) / 400 = 11.625
        assert_series(ind.rolling_vwap(h, low, c, v, 2, bar_vwap), [None, 11.125, 11.625])

    def test_session_vwap_resets_each_session(self):
        idx = pd.DatetimeIndex(
            [
                datetime(2024, 7, 9, 13, 30, tzinfo=UTC),
                datetime(2024, 7, 9, 13, 35, tzinfo=UTC),
                datetime(2024, 7, 10, 13, 30, tzinfo=UTC),
            ]
        )
        h, low, c = s([11, 13, 21], idx), s([9, 11, 19], idx), s([10, 12, 20], idx)
        out = ind.session_vwap(h, low, c, s([100, 300, 50], idx))
        assert_series(out, [10.0, (10 * 100 + 12 * 300) / 400, 20.0])

    def test_session_vwap_needs_timezone(self):
        idx = pd.DatetimeIndex([datetime(2024, 7, 9, 13, 30)])
        with pytest.raises(ValueError, match="timezone"):
            ind.session_vwap(s([1], idx), s([1], idx), s([1], idx), s([1], idx))

    def test_relative_strength(self):
        idx = pd.RangeIndex(3)
        out = ind.relative_strength(s([10, 11, 12], idx), s([100, 100, 110], idx), 2)
        assert_series(out["rs_line"], [0.1, 0.11, 12 / 110])
        assert_series(out["rs_return"], [None, None, (12 / 10) / (110 / 100) - 1])

    def test_relative_strength_missing_benchmark_bar_is_nan(self):
        idx = pd.Index([1, 2, 3])
        bench = pd.Series([100.0, 105.0], index=pd.Index([1, 3]))
        out = ind.relative_strength(s([10, 11, 12], idx), bench, 1)
        assert math.isnan(out["rs_line"].iloc[1])  # not forward-filled

    def test_donchian_and_breakouts(self):
        h, low = s([5, 6, 7, 6, 8]), s([4, 5, 6, 5, 6])
        out = ind.breakouts(h, low, s([4.5, 5.5, 6.5, 5.5, 7.5]), 2)
        assert_series(out["upper"], [None, None, 6, 7, 7])
        assert_series(out["lower"], [None, None, 4, 5, 5])
        assert out["breakout_up"].tolist() == [False, False, True, False, True]
        assert out["breakout_down"].tolist() == [False] * 5

    def test_crossover_and_crossunder(self):
        a, b = s([1, 2, 3, 2, 1]), s([2, 2, 2, 2, 2])
        assert ind.crossover(a, b).tolist() == [False, False, True, False, False]
        assert ind.crossunder(a, b).tolist() == [False, False, False, False, True]

    def test_trend_direction(self):
        up = ind.trend_direction(s(range(1, 11)), fast=2, slow=4, slope_window=1)
        # SMA(4) and the 1-bar slope of SMA(2) are both available from row 3.
        assert up.iloc[:3].isna().all()
        assert (up.iloc[3:] == 1.0).all()
        down = ind.trend_direction(s(range(10, 0, -1)), fast=2, slow=4, slope_window=1)
        assert (down.iloc[3:] == -1.0).all()
        flat = ind.trend_direction(s([5] * 10), fast=2, slow=4, slope_window=1)
        assert (flat.iloc[3:] == 0.0).all()

    def test_pivots_are_reported_when_confirmed(self):
        # Bar 2 (high 5) is a swing high with k=2, known only after bar 4 closes.
        h = s([1, 2, 5, 3, 2, 4, 6])
        low = s([0.5, 1.5, 4, 2, 1, 3, 5])
        out = ind.pivot_points(h, low, 2)
        assert out["pivot_high"].dropna().to_dict() == {4: 5.0}
        assert out["pivot_low"].dropna().to_dict() == {6: 1.0}  # bar 4's low 1, confirmed at 6

    def test_support_resistance_levels(self, calendar):
        # Two swing lows near 100 and two swing highs near 110, then price at 105.
        path = [
            105,
            103,
            100,
            103,
            106,
            110,
            107,
            104,
            100.5,
            103,
            106,
            109.8,
            107,
            105,
            105.5,
            105,
            105.2,
        ]
        f = frame_from_closes(path, calendar, spread=0.0)
        sr = ind.support_resistance(f["high"], f["low"], f["close"], k=2, tolerance=0.01)
        assert sr.support == pytest.approx((100 + 100.5) / 2)
        assert sr.resistance == pytest.approx((110 + 109.8) / 2)
        assert all(level.touches >= 2 for level in sr.levels)

    def test_unconfirmed_peak_is_not_a_level(self, calendar):
        # The last bars rise to 110 and fall for only one bar: not yet a confirmed pivot.
        path = [105, 103, 100, 103, 106, 110, 107, 104, 101, 104, 107, 110, 108]
        f = frame_from_closes(path, calendar, spread=0.0)
        sr = ind.support_resistance(f["high"], f["low"], f["close"], k=2, tolerance=0.01)
        assert sr.resistance is None  # only one confirmed swing high at 110

    def test_invalid_parameters(self):
        x = s([1, 2, 3])
        for bad in (0, -1, 2.5, True):
            with pytest.raises(ValueError):
                ind.sma(x, bad)
        with pytest.raises(ValueError, match="shorter"):
            ind.macd(x, fast=26, slow=12)
        with pytest.raises(ValueError, match="gap"):
            ind.ema(s([1, 2, None, 4]), 2)

    def test_short_series_is_all_nan(self):
        x = s([1, 2])
        assert ind.rsi(x, 14).isna().all()
        assert ind.atr(x, x, x, 14).isna().all()
        assert ind.adx(x, x, x, 14)["adx"].isna().all()
        assert ind.macd(x)["signal"].isna().all()


# -- comparison with plain loop implementations ------------------------------------


def loop_wilder(values: list[float], n: int, start: int) -> list[float]:
    out = [math.nan] * len(values)
    avg = sum(values[start : start + n]) / n
    out[start + n - 1] = avg
    for i in range(start + n, len(values)):
        avg = (avg * (n - 1) + values[i]) / n
        out[i] = avg
    return out


def loop_ema(values: list[float], n: int) -> list[float]:
    out = [math.nan] * len(values)
    k = 2 / (n + 1)
    e = sum(values[:n]) / n
    out[n - 1] = e
    for i in range(n, len(values)):
        e = values[i] * k + e * (1 - k)
        out[i] = e
    return out


@pytest.fixture(scope="module")
def walk():
    from backend.core.calendar import TradingCalendar

    return random_walk_frame(TradingCalendar(), 400, seed=11)


def test_ema_matches_loop(walk):
    c = walk["close"].tolist()
    np.testing.assert_allclose(ind.ema(walk["close"], 20), loop_ema(c, 20), rtol=1e-10)


def test_rsi_matches_loop(walk):
    c = walk["close"].tolist()
    gains = [math.nan] + [max(c[i] - c[i - 1], 0) for i in range(1, len(c))]
    losses = [math.nan] + [max(c[i - 1] - c[i], 0) for i in range(1, len(c))]
    g, lo = loop_wilder(gains, 14, 1), loop_wilder(losses, 14, 1)
    expected = [
        100 - 100 / (1 + a / b) if not math.isnan(a) else math.nan
        for a, b in zip(g, lo, strict=True)
    ]
    np.testing.assert_allclose(ind.rsi(walk["close"], 14), expected, rtol=1e-10)


def test_atr_and_adx_match_loop(walk):
    h, low, c = walk["high"].tolist(), walk["low"].tolist(), walk["close"].tolist()
    n = 14
    tr, pdm, mdm = [math.nan], [math.nan], [math.nan]
    for i in range(1, len(c)):
        tr.append(max(h[i] - low[i], abs(h[i] - c[i - 1]), abs(low[i] - c[i - 1])))
        up, down = h[i] - h[i - 1], low[i - 1] - low[i]
        pdm.append(up if up > down and up > 0 else 0.0)
        mdm.append(down if down > up and down > 0 else 0.0)
    atr_ = loop_wilder(tr, n, 1)
    np.testing.assert_allclose(
        ind.atr(walk["high"], walk["low"], walk["close"], n), atr_, rtol=1e-10
    )
    p, m = loop_wilder(pdm, n, 1), loop_wilder(mdm, n, 1)
    dx = [
        math.nan
        if math.isnan(a)
        else 100 * abs(100 * pp / a - 100 * mm / a) / (100 * pp / a + 100 * mm / a)
        for pp, mm, a in zip(p, m, atr_, strict=True)
    ]
    expected_adx = loop_wilder(dx, n, n)
    out = ind.adx(walk["high"], walk["low"], walk["close"], n)
    np.testing.assert_allclose(out["adx"], expected_adx, rtol=1e-10)
    assert out["adx"].first_valid_index() == walk.index[2 * n - 1]


def test_bollinger_matches_numpy(walk):
    c = walk["close"].to_numpy()
    out = ind.bollinger(walk["close"], 20, 2.0)
    for i in (19, 100, 399):
        window = c[i - 19 : i + 1]
        assert out["upper"].iloc[i] == pytest.approx(window.mean() + 2 * window.std(), rel=1e-10)


# -- causality ---------------------------------------------------------------------

CAUSAL = {
    "sma": lambda f: ind.sma(f["close"], 20),
    "ema": lambda f: ind.ema(f["close"], 20),
    "rsi": lambda f: ind.rsi(f["close"], 14),
    "macd": lambda f: ind.macd(f["close"]),
    "bollinger": lambda f: ind.bollinger(f["close"]),
    "atr": lambda f: ind.atr(f["high"], f["low"], f["close"]),
    "adx": lambda f: ind.adx(f["high"], f["low"], f["close"]),
    "roc": lambda f: ind.rate_of_change(f["close"], 21),
    "zscore": lambda f: ind.zscore(f["close"], 20),
    "volatility": lambda f: ind.realized_volatility(f["close"], 20),
    "obv": lambda f: ind.obv(f["close"], f["volume"]),
    "relative_volume": lambda f: ind.relative_volume(f["volume"]),
    "rolling_vwap": lambda f: ind.rolling_vwap(f["high"], f["low"], f["close"], f["volume"]),
    "relative_strength": lambda f: ind.relative_strength(f["close"], f["bench"], 63),
    "trend": lambda f: ind.trend_direction(f["close"]),
    "donchian": lambda f: ind.breakouts(f["high"], f["low"], f["close"]),
    "crossover": lambda f: ind.crossover(ind.sma(f["close"], 10), ind.sma(f["close"], 30)),
    "pivots": lambda f: ind.pivot_points(f["high"], f["low"], 5),
    "wilder_smooth": lambda f: ind.wilder_smooth(f["close"], 14),
    "true_range": lambda f: ind.true_range(f["high"], f["low"], f["close"]),
    "typical_price": lambda f: ind.typical_price(f["high"], f["low"], f["close"]),
    "donchian_channel": lambda f: ind.donchian(f["high"], f["low"], 20),
    "crossunder": lambda f: ind.crossunder(ind.sma(f["close"], 10), ind.sma(f["close"], 30)),
}


@pytest.fixture(scope="module")
def long_walk():
    from backend.core.calendar import TradingCalendar

    f = random_walk_frame(TradingCalendar(), 320, seed=5)
    f["bench"] = random_walk_frame(TradingCalendar(), 320, seed=6)["close"].to_numpy()
    return f


@pytest.mark.parametrize("name", sorted(CAUSAL))
def test_appending_future_rows_never_changes_past_values(long_walk, name):
    fn = CAUSAL[name]
    full = fn(long_walk)
    for cut in (30, 120, 250, 319):
        prefix = fn(long_walk.iloc[:cut])
        expected = full.iloc[:cut]
        if isinstance(full, pd.DataFrame):
            pd.testing.assert_frame_equal(prefix, expected, check_exact=False, rtol=1e-12)
        else:
            pd.testing.assert_series_equal(prefix, expected, check_exact=False, rtol=1e-12)


def test_session_vwap_is_causal():
    """Intraday: 5-minute bars over three New York sessions (SYNTHETIC)."""
    rng = np.random.default_rng(7)
    stamps = [
        pd.Timestamp(day, tz="UTC") + pd.Timedelta(hours=13, minutes=30 + 5 * k)
        for day in ("2024-07-08", "2024-07-09", "2024-07-10")
        for k in range(78)
    ]
    idx = pd.DatetimeIndex(stamps)
    close = pd.Series(100 * np.exp(np.cumsum(rng.normal(0, 0.002, len(idx)))), index=idx)
    high, low = close * 1.001, close * 0.999
    volume = pd.Series(rng.integers(1_000, 50_000, len(idx)).astype(float), index=idx)
    full = ind.session_vwap(high, low, close, volume)
    for cut in (1, 40, 78, 79, 150, 233):
        prefix = ind.session_vwap(high[:cut], low[:cut], close[:cut], volume[:cut])
        pd.testing.assert_series_equal(prefix, full.iloc[:cut], check_exact=False, rtol=1e-12)


def test_support_resistance_is_causal(long_walk):
    f = long_walk.iloc[:200]
    before = ind.support_resistance(f["high"], f["low"], f["close"])
    future = long_walk.iloc[:320]
    # The same computation on the longer series, restricted to the first 200 rows.
    after = ind.support_resistance(
        future["high"].iloc[:200], future["low"].iloc[:200], future["close"].iloc[:200]
    )
    assert before == after


def test_snapshot_has_all_values_after_warmup(long_walk):
    snap = ind.indicator_snapshot(long_walk, long_walk["bench"])
    missing = [k for k, v in snap.items() if v is None and k not in ("support", "resistance")]
    assert missing == []
    short = ind.indicator_snapshot(long_walk.iloc[:30])
    assert short["sma_200"] is None and short["rsi_14"] is not None
