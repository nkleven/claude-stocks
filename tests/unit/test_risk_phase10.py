"""Phase 10 risk checks: portfolio open risk, sector concentration, market regime.

Each limit is tested at, just below and just above its threshold. Made-up numbers.
"""

from __future__ import annotations

from dataclasses import replace

import pytest

from backend.core.config import RiskConfig
from backend.risk.engine import RiskEngine
from backend.risk.models import Holding, OrderIntent, OrderSide, PendingOrder
from tests.unit.test_risk_engine import buy, close, market, portfolio, run, sym

# 2% of 100,000 = 2,000 portfolio risk budget; sector limit 40% = 40,000.
CFG = RiskConfig(max_position_pct=0.20, max_open_positions=5)
ENGINE = RiskEngine(CFG, "sha")


def held(symbol, qty, price=100.0, stop=None):
    return Holding(symbol, qty, price, price, stop=stop)


def mk(**kw):
    m = market({"BBB": sym(), "CCC": sym()})
    return replace(m, **kw)


@pytest.mark.parametrize(
    ("committed", "expected_qty"),
    [
        (1_500.0, 500),  # 500 left / $1 per share = 500
        (1_999.0, 1),
        (2_000.0, 0),  # exactly at the budget: no room
        (2_500.0, 0),
    ],
)
def test_portfolio_risk_budget(committed, expected_qty):
    # Holding BBB: 100 shares at 100 with stop 100 - committed/100.
    h = held("BBB", 100, stop=100.0 - committed / 100)
    pf = portfolio(holdings={"BBB": h})
    d = run(buy(stop=99.0), pf, mk(), engine=ENGINE)
    c = d.check("portfolio_risk")
    assert c.max_qty == expected_qty
    assert c.observed["open_risk"] == pytest.approx(committed)
    assert d.approved is (expected_qty >= 1)


def test_position_without_known_stop_counts_whole_value():
    pf = portfolio(holdings={"BBB": held("BBB", 10, stop=None)})  # 1,000 value
    c = run(buy(stop=99.0), pf, mk(), engine=ENGINE).check("portfolio_risk")
    assert c.observed["open_risk"] == pytest.approx(1_000.0)
    assert c.observed["positions_without_known_stop"] == ["BBB"]
    assert c.max_qty == 1_000


def test_pending_entries_count_toward_open_risk():
    pending = [PendingOrder("BBB", OrderSide.BUY, OrderIntent.OPEN, 100, 100.0, "p", stop=90.0)]
    c = run(buy(stop=99.0), portfolio(pending=pending), mk(), engine=ENGINE).check("portfolio_risk")
    assert c.observed["open_risk"] == pytest.approx(1_000.0)


def test_exits_are_not_limited_by_portfolio_risk():
    pf = portfolio(holdings={"AAA": held("AAA", 100, stop=None)})
    d = run(close(), pf, mk(), engine=ENGINE)
    assert d.approved and "portfolio_risk" not in [c.name for c in d.checks]


@pytest.mark.parametrize(
    ("value", "expected_qty"), [(39_000.0, 10), (39_900.0, 1), (40_000.0, 0), (41_000.0, 0)]
)
def test_sector_exposure(value, expected_qty):
    qty = int(value / 100)
    pf = portfolio(holdings={"BBB": held("BBB", qty, stop=100.0)})
    m = mk(sectors={"AAA": "Technology", "BBB": "Technology", "CCC": "Energy"})
    c = run(
        buy(),
        pf,
        m,
        engine=RiskEngine(CFG.model_copy(update={"max_portfolio_risk_pct": 0.10}), "s"),
    ).check("sector_exposure")
    assert c.observed["sector"] == "Technology"
    assert c.max_qty == expected_qty


def test_other_sectors_do_not_count_and_unknowns_group_together():
    pf = portfolio(holdings={"BBB": held("BBB", 400, stop=100.0)})
    other = mk(sectors={"AAA": "Technology", "BBB": "Energy"})
    assert run(buy(), pf, other, engine=ENGINE).check("sector_exposure").observed[
        "sector_value"
    ] == pytest.approx(0.0)
    unknown = mk(sectors={})
    c = run(buy(), pf, unknown, engine=ENGINE).check("sector_exposure")
    assert c.observed["sector"] == "unknown" and c.observed["sector_value"] == pytest.approx(
        40_000.0
    )
    assert c.max_qty == 0


def test_regime_blocks_new_entries_but_not_exits():
    m = mk(regime="strong_bearish", regime_allows_entries=False, regime_exposure_multiplier=0.0)
    d = run(buy(), portfolio(), m, engine=ENGINE)
    assert not d.approved and "market_regime" in d.failed
    pf = portfolio(holdings={"AAA": held("AAA", 10, stop=90.0)})
    assert run(close(), pf, m, engine=ENGINE).approved


@pytest.mark.parametrize(("multiplier", "expected"), [(1.0, 200), (0.5, 200), (0.25, 200)])
def test_regime_multiplier_scales_gross_exposure(multiplier, expected):
    # 80% x multiplier of 100,000; 60,000 already invested in other sectors.
    holdings = {f"H{i}": held(f"H{i}", 200, stop=100.0) for i in range(3)}  # 3 x 20,000 = 60,000
    m = mk(
        regime="neutral",
        regime_exposure_multiplier=multiplier,
        sectors={"H0": "A", "H1": "B", "H2": "C", "AAA": "D"},
    )
    c = run(buy(), portfolio(holdings=holdings), m, engine=ENGINE).check("gross_exposure")
    room = 100_000 * 0.80 * multiplier - 60_000
    assert c.max_qty == max(0, int(room // 100))
    assert c.limit["effective_pct"] == pytest.approx(0.80 * multiplier)
    del expected


@pytest.mark.parametrize("bad", [float("nan"), -1.0, 2.0])
def test_invalid_multiplier_never_loosens(bad):
    m = mk(regime_exposure_multiplier=bad)
    c = run(buy(), portfolio(), m, engine=ENGINE).check("gross_exposure")
    assert c.max_qty == 0


def test_spec_limits_load_from_shipped_config():
    from backend.core.config import load_trading_config

    risk = load_trading_config("config/trading.yaml").config.risk
    assert risk.max_risk_per_trade_pct == 0.005
    assert risk.max_open_positions == 5
    assert risk.max_portfolio_risk_pct == 0.02
    assert risk.max_daily_loss_pct == 0.015
    assert risk.max_drawdown_pct == 0.08
    assert risk.max_position_pct == 0.20


def test_portfolio_risk_cannot_be_below_per_trade_risk():
    with pytest.raises(ValueError, match="max_portfolio_risk_pct"):
        RiskConfig(max_risk_per_trade_pct=0.01, max_portfolio_risk_pct=0.005)
