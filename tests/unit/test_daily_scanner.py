"""Deterministic scanner analysis; generated prices are not real market data."""

from datetime import UTC, datetime

import numpy as np
import pytest

from backend.core.config import DEFAULT_TRADING_CONFIG, ScannerConfig, load_trading_config
from backend.scanner.analysis import chart, quality_checks, snapshot
from backend.scanner.ranking import Candidate, score
from backend.scanner.risk import preview
from tests.unit.test_scanner import CAL, GOOD, bars, run


def test_invalid_and_unknown_data_do_not_pass():
    f = bars()
    f.iloc[-1, f.columns.get_loc("volume")] = np.nan
    assert "invalid_data" in run(f).reasons
    from dataclasses import replace

    assert "not_tradable" in run(bars(), replace(GOOD, tradable=False)).reasons
    assert "tradability_unknown" in run(bars(), replace(GOOD, tradable=None)).reasons
    assert "halted" in run(bars(), replace(GOOD, halted=True)).reasons
    assert "spread_too_wide" in run(bars(), spread_pct=float("nan")).reasons


def test_snapshot_is_complete_and_causal():
    f = bars(n=300)
    m = snapshot(f.iloc[:-10], f["close"].iloc[:-10])
    assert m["relative_strength_63"] == pytest.approx(0)
    assert m["momentum_5"] == pytest.approx(f["close"].iloc[-11] / f["close"].iloc[-16] - 1)
    assert all(k in m for k in ("sma_100", "ema_9", "ema_21", "avg_volume_50", "gap_pct"))
    points = chart(f.iloc[:-10])
    assert points[-1]["close"] == m["close"]
    assert points[-1]["sma_20"] == m["sma_20"]


@pytest.mark.parametrize("strategy", ["momentum", "breakout", "trend_following", "pullback"])
def test_scanner_quality_checks_are_structured_and_do_not_force_setups(strategy):
    f = bars()
    m = snapshot(f, f["close"])
    checks = quality_checks(strategy, m)
    assert all(set(c) == {"name", "passed"} for c in checks)
    if strategy == "momentum":
        assert not all(c["passed"] for c in checks)  # zero relative strength
    if strategy == "breakout":
        assert not next(c["passed"] for c in checks if c["name"] == "volume_confirmation")


def test_objective_scores_do_not_depend_on_ai_or_confidence():
    a = Candidate("AAA", "momentum", 0.1, 2, 100, 95, 110, "setup")
    b = Candidate(
        "BBB",
        "momentum",
        1,
        2,
        100,
        95,
        110,
        "setup",
        forecast={"horizons": [{"horizon": 5, "probability_up": 0.99}]},
    )
    for c in (a, b):
        c.metrics = {
            "close": 100,
            "sma_20": 95,
            "sma_50": 90,
            "sma_200": 80,
            "ema_9": 98,
            "ema_21": 94,
            "adx_14": 30,
            "momentum_20": 0.1,
            "momentum_5": 0.03,
            "macd_histogram": 1,
        }
        c.relative_strength = 0.2
        c.volume_ratio = 2
        c.all_setups = ["momentum", "breakout", "trend_following", "pullback"]
        c.regime_suitability = c.execution_quality = 1
        c.risk = {"effective_reward_risk": 3}
    out = score([b, a], ScannerConfig().weights)
    assert [c.symbol for c in out] == ["AAA", "BBB"]
    assert a.score == b.score == 100
    assert sum(a.components.values()) == 100
    assert "ai" not in a.components


def test_risk_preview_sizes_with_most_restrictive_constraint_and_no_approval():
    risk = load_trading_config(DEFAULT_TRADING_CONFIG).config.risk
    cfg = ScannerConfig(slippage_pct=0)
    out = preview(
        "AAA",
        50,
        48,
        54,
        {"avg_volume": 2e6, "avg_dollar_volume": 1e8, "spread_pct": 0},
        cfg,
        risk,
        datetime(2024, 7, 9, 22, tzinfo=UTC),
        CAL,
        None,
        "test",
    )
    assert out["eligible"]
    assert out["shares"] == 50 and out["dollar_risk"] == 100
    assert not out["execution_approved"]
    assert out["risk_pct"] == 0.005
    assert out["max_shares_exposure"] == 80
    blocked = preview(
        "AAA",
        50,
        48,
        54,
        {"avg_volume": 2e6, "avg_dollar_volume": 1e8},
        cfg,
        risk,
        datetime(2024, 7, 9, 22, tzinfo=UTC),
        CAL,
        {"regime": "unknown", "allow_new_entries": False},
        "test",
    )
    assert not blocked["eligible"] and blocked["shares"] == 0


def test_scanner_config_rejects_bad_weights_and_oversized_publication():
    with pytest.raises(ValueError):
        ScannerConfig(weights={"ai": 100})
    with pytest.raises(ValueError):
        ScannerConfig(top_n=21)
