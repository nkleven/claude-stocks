"""Eligibility screen and ranking (pure functions). SYNTHETIC bars only."""

from __future__ import annotations

from datetime import date

import numpy as np
import pytest

from backend.core.calendar import TradingCalendar
from backend.core.config import ScannerConfig
from backend.scanner.eligibility import Listing, screen
from backend.scanner.ranking import WEIGHTS, Candidate, score
from tests.fixtures import frame_from_closes, start_for

CAL = TradingCalendar()
LAST = date(2024, 7, 9)
N = 260
GOOD = Listing(
    "AAA", name="A", exchange="NASDAQ", instrument_type="CS", market_cap=5e9, tradable=True
)


def bars(n=N, *, price=100.0, vol=0.015, volume=1_000_000.0, seed=1, end=LAST, shock=None):
    rng = np.random.default_rng(seed)
    r = rng.normal(0.0, vol, n)
    if shock is not None:
        r[shock[0]] = shock[1]
    closes = price * np.exp(np.cumsum(r))
    closes *= price / closes[-1]
    return frame_from_closes(closes, CAL, start=start_for(CAL, end, n), volumes=[volume] * n)


def expected(n=N, end=LAST):
    return CAL.sessions(start_for(CAL, end, n), end)


def run(frame, listing=GOOD, cfg=None, **kw):
    return screen(
        listing,
        frame,
        cfg or ScannerConfig(),
        expected_sessions=kw.pop("exp", expected()),
        last_session=kw.pop("last", LAST),
        **kw,
    )


def test_liquid_stock_with_full_history_is_eligible_and_flags_unknown_spread():
    out = run(bars())
    assert out.eligible, out.reasons
    assert "spread_unknown" in out.flags
    assert out.metrics["avg_dollar_volume"] == pytest.approx(1e8, rel=0.2)


@pytest.mark.parametrize(
    ("frame_kw", "listing", "kw", "reason"),
    [
        ({"price": 3.0, "volume": 1e7}, GOOD, {}, "price_below_minimum"),
        ({"volume": 10_000}, GOOD, {}, "illiquid"),
        ({"vol": 0.001}, GOOD, {}, "volatility_too_low"),
        ({"vol": 0.12}, GOOD, {}, "volatility_too_high"),
        ({"shock": (200, 0.9)}, GOOD, {}, "unexplained_gap"),
        ({"n": 100}, GOOD, {}, "insufficient_history"),
        ({}, Listing("AAA", exchange="NASDAQ", instrument_type="ETF"), {}, "not_common_stock"),
        ({}, Listing("AAA", exchange="OTC", instrument_type="CS"), {}, "exchange_not_allowed"),
        (
            {},
            Listing("AAA", exchange="NYSE", instrument_type="CS", delisted=True),
            {},
            "inactive_or_delisted",
        ),
        ({}, GOOD, {"sessions_to_earnings": 1}, "earnings_soon"),
        ({}, GOOD, {"spread_pct": 0.02}, "spread_too_wide"),
        (
            {},
            Listing("AAA", exchange="NYSE", instrument_type="CS", market_cap=1e8),
            {},
            "market_cap_below_minimum",
        ),
    ],
)
def test_exclusions(frame_kw, listing, kw, reason):
    out = run(bars(**frame_kw), listing, **kw)
    assert not out.eligible
    assert reason in out.reasons


def test_stale_data_is_excluded():
    out = run(bars(end=date(2024, 7, 3)))
    assert "stale_or_halted" in out.reasons


def test_missing_sessions_are_excluded():
    f = bars()
    f = f.drop(f.index[100:110])
    out = run(f)
    assert "incomplete_data" in out.reasons


def test_no_bars():
    out = run(bars().iloc[0:0])
    assert out.reasons == ["no_data"] and not out.eligible


def test_unknown_policies_can_exclude():
    cfg = ScannerConfig(unknown_spread="exclude", unknown_listing="exclude")
    out = run(bars(), Listing("AAA"), cfg)
    assert {"spread_unknown", "listing_unknown"} <= set(out.reasons)


def cand(sym, conf=0.5, rr=2.0, rs=None, vr=None, forecast=None, strategy="breakout"):
    return Candidate(sym, strategy, conf, rr, 100, 95, 110, "r", rs, vr, forecast)


def test_ranking_orders_by_score_and_ties_by_symbol():
    out = score([cand("BBB"), cand("AAA"), cand("CCC", conf=0.9, rs=0.1, vr=2.0)])
    assert [c.symbol for c in out] == ["CCC", "AAA", "BBB"]
    assert all(0 <= c.score <= 100 for c in out)
    assert set(out[0].components) == set(WEIGHTS)


def test_uncalibrated_forecast_gets_no_ai_credit_and_no_probability():
    fc = {
        "best_horizon": None,
        "horizons": [{"horizon": 5, "probability_up": None, "probability_up_score": 0.9}],
    }
    c = score([cand("AAA", forecast=fc)])[0]
    assert c.components["ai"] == 0.0
    assert c.probability_up is None
    assert c.horizon == 5  # breakout's typical holding period


def test_calibrated_forecast_raises_score_and_sets_horizon():
    fc = {
        "best_horizon": 10,
        "horizons": [
            {
                "horizon": 10,
                "probability_up": 0.62,
                "risk_adjusted_return": 0.3,
                "expected_return": 0.02,
            }
        ],
    }
    with_ai, without = score([cand("AAA", forecast=fc), cand("BBB")])
    assert with_ai.symbol == "AAA" and with_ai.score > without.score
    assert with_ai.horizon == 10 and with_ai.probability_up == 0.62
    assert with_ai.expected_return == 0.02
