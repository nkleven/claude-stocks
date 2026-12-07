"""Risk engine: every limit at, just below and just above its threshold.

Prices and portfolios here are made-up numbers chosen to hit thresholds exactly.
"""

from __future__ import annotations

import math
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

import numpy as np
import pytest

from backend.core.config import RiskConfig
from backend.risk.engine import CHECK_ORDER, RiskEngine, correlation, floor_qty, reached
from backend.risk.models import (
    ControlState,
    HaltReason,
    Holding,
    MarketState,
    OrderIntent,
    OrderProposal,
    OrderSide,
    PendingOrder,
    PortfolioState,
    PriceSnapshot,
    SymbolMarket,
)

NOW = datetime(2024, 7, 10, 15, 0, tzinfo=UTC)  # 11:00 New York
OPEN = datetime(2024, 7, 10, 13, 30, tzinfo=UTC)
CLOSE = datetime(2024, 7, 10, 20, 0, tzinfo=UTC)
WINDOW = (datetime(2024, 7, 10, 13, 45, tzinfo=UTC), datetime(2024, 7, 10, 19, 45, tzinfo=UTC))
DATES = tuple(date(2024, 4, 1) + timedelta(days=i) for i in range(60))


def returns(seed: int) -> np.ndarray:
    return np.random.default_rng(seed).normal(0, 0.01, len(DATES))


def correlated(base: np.ndarray, rho: float, seed: int) -> np.ndarray:
    """A series whose sample correlation with ``base`` is exactly ``rho``."""
    a = (base - base.mean()) / base.std()
    z = np.random.default_rng(seed).normal(size=len(base))
    z = z - z.mean()
    z = z - (z @ a) / (a @ a) * a
    z = z / z.std()
    return 0.01 * (rho * a + math.sqrt(1 - rho**2) * z)


def sym(price=100.0, adv=1_000_000.0, ret=None, stale=False, issues=()):
    return SymbolMarket(
        price=PriceSnapshot(
            price, NOW - timedelta(seconds=5), "quote", stale, "old" if stale else "fresh"
        ),
        avg_daily_volume=adv,
        avg_dollar_volume=adv * price,
        returns=ret,
        issues=tuple(issues),
    )


def market(symbols=None, submit_at=NOW, window=WINDOW, session=True):
    symbols = symbols or {}
    symbols.setdefault("AAA", sym(ret=returns(1)))
    return MarketState(
        submit_at=submit_at,
        session_open=OPEN if session else None,
        session_close=CLOSE if session else None,
        window_start=window[0] if session else None,
        window_end=window[1] if session else None,
        symbols=symbols,
        return_dates=DATES,
    )


def portfolio(equity=100_000.0, **kw):
    base = dict(
        as_of=NOW,
        equity=equity,
        cash=equity,
        buying_power=equity,
        start_of_day_equity=equity,
        peak_equity=equity,
    )
    base.update(kw)
    return PortfolioState(**base)


def buy(qty=None, stop=99.9, price=100.0, symbol="AAA", key="k1", target=None, **kw):
    return OrderProposal(
        symbol=symbol,
        side=OrderSide.BUY,
        intent=OrderIntent.OPEN,
        reference_price=price,
        idempotency_key=key,
        decided_at=NOW,
        stop=stop,
        target=target,
        requested_qty=qty,
        **kw,
    )


def close(symbol="AAA", qty=None, side=OrderSide.SELL, key="c1"):
    return OrderProposal(
        symbol=symbol,
        side=side,
        intent=OrderIntent.CLOSE,
        reference_price=100.0,
        idempotency_key=key,
        decided_at=NOW,
        requested_qty=qty,
    )


# Tests of the original limits isolate them from the aggregate checks added in
# Phase 10 (portfolio open risk, sector exposure); those have their own tests below.
LEGACY = RiskConfig(max_portfolio_risk_pct=0.10, max_sector_exposure_pct=1.0)
ENGINE = RiskEngine(LEGACY, "sha")


def run(proposal=None, pf=None, mk=None, controls=None, engine=ENGINE):
    return engine.evaluate(
        proposal or buy(), pf or portfolio(), mk or market(), controls or ControlState()
    )


def holding(symbol, value, price=100.0, qty_sign=1):
    # Stop at the market price: no open risk, so only the limit under test binds.
    return Holding(symbol, qty_sign * int(value / price), price, price, stop=price)


# -- helpers -----------------------------------------------------------------------------


def test_reached_and_floor_qty():
    assert reached(0.02, 0.02) and reached(0.0200001, 0.02) and not reached(0.0199999, 0.02)
    assert floor_qty(999.9999999999976) == 1000  # rounding noise is not a lost share
    assert floor_qty(999.99) == 999
    assert floor_qty(-3) == 0 and floor_qty(float("nan")) == 0 and floor_qty(float("inf")) == 0


def test_correlation_construction_and_unknowns():
    base = returns(1)
    for rho in (0.69, 0.70, 0.71, -0.5):
        assert correlation(base, correlated(base, rho, 7), 30) == pytest.approx(rho, abs=1e-12)
    short = base.copy()
    short[:45] = np.nan
    assert correlation(base, short, 30) is None  # 15 overlapping observations
    assert correlation(base, np.zeros(len(DATES)), 30) is None  # no variation
    assert correlation(None, base, 30) is None


# -- a clean approval -----------------------------------------------------------------


def cheap_market():
    """$20 stock with $40M daily dollar volume: risk per trade is the binding limit."""
    return market({"AAA": sym(price=20.0, adv=2_000_000.0, ret=returns(1))})


def test_clean_approval_records_every_check():
    # 100,000 x 0.5% = $500 budget; $2 risk per share -> 250 shares ($5,000, under 10%)
    d = run(buy(stop=18.0, price=20.0), mk=cheap_market())
    assert d.approved and d.approved_qty == 250 and d.binding_limit == "risk_per_trade"
    names = [c.name for c in d.checks]
    assert names == [n for n in CHECK_ORDER if n != "close_position"]
    assert all(c.passed for c in d.checks) and d.reasons == []
    assert d.config_sha256 == "sha" and d.market_price == 20.0 and d.halt is None
    risk = d.check("risk_per_trade")
    assert risk.observed["risk_per_share"] == 2.0 and risk.limit["max_risk_per_trade_pct"] == 0.005


def test_decisions_are_deterministic_and_inputs_unchanged():
    p, pf, mk = buy(stop=18.0, price=20.0), portfolio(), cheap_market()
    assert run(p, pf, mk) == run(p, pf, mk)
    with pytest.raises(AttributeError):
        pf.equity = 1  # frozen
    with pytest.raises(Exception):  # noqa: B017 - pydantic frozen model
        ENGINE.config.max_risk_per_trade_pct = 0.5


# -- sizing limits: at, just below, just above ------------------------------------------


@pytest.mark.parametrize(
    ("requested", "approved", "binding"),
    [(250, 250, "requested"), (249, 249, "requested"), (251, 250, "risk_per_trade")],
)
def test_risk_per_trade(requested, approved, binding):
    d = run(buy(qty=requested, stop=18.0, price=20.0), mk=cheap_market())
    assert d.approved and d.approved_qty == approved
    assert d.binding_limit == binding  # at 250 both allow 250; ties resolve by name
    assert d.approved_qty * 2.0 <= 500.0


def test_risk_per_trade_exact_budget_is_not_lost_to_rounding():
    # $300 budget, 10.3 - 10.0 = 0.30000000000000071 per share -> 1000 shares, not 999
    d = run(
        buy(stop=10.0, price=10.3),
        pf=portfolio(60_000.0),
        mk=market({"AAA": sym(10.3, 10_000_000, returns(1))}),
    )
    assert d.check("risk_per_trade").max_qty == 1000


@pytest.mark.parametrize(("requested", "approved"), [(100, 100), (99, 99), (101, 100)])
def test_position_size(requested, approved):
    # 10% of 100,000 at $100 -> 100 shares (risk would allow 5,000)
    d = run(buy(qty=requested, stop=99.9))
    assert d.approved and d.approved_qty == approved
    if requested > 100:
        assert d.binding_limit == "position_size"


def uncorrelated_market(**extra):
    symbols = {"AAA": sym(ret=returns(1))}
    for i, s in enumerate(["H1", "H2", "H3", "H4", "H5", "H6", "H7", "H8", "H9", "H10"]):
        symbols[s] = sym(ret=returns(100 + i))
    symbols.update(extra)
    return market(symbols)


@pytest.mark.parametrize(("requested", "approved"), [(50, 50), (49, 49), (51, 50)])
def test_gross_exposure(requested, approved):
    # 80% of 100,000 = 80,000; 75,000 held in uncorrelated names -> room 5,000 -> 50 shares
    held = {f"H{i}": holding(f"H{i}", 15_000) for i in range(1, 6)}
    pf = portfolio(holdings=held, cash=25_000, buying_power=25_000)
    d = run(buy(qty=requested), pf, uncorrelated_market())
    assert d.approved and d.approved_qty == approved, d.reasons
    if requested > 50:
        assert d.binding_limit == "gross_exposure"


@pytest.mark.parametrize(("held_value", "ok"), [(79_900, True), (80_000, False), (80_100, False)])
def test_gross_exposure_full(held_value, ok):
    held = {
        "H1": holding("H1", held_value - 70_000),
        **{f"H{i}": holding(f"H{i}", 17_500) for i in range(2, 6)},
    }
    assert sum(h.market_value for h in held.values()) == held_value
    d = run(buy(), portfolio(holdings=held), uncorrelated_market())
    assert d.approved is ok
    if not ok:
        assert d.binding_limit == "gross_exposure"


def test_pending_entries_count_against_gross_exposure_and_buying_power():
    held = {f"H{i}": holding(f"H{i}", 15_000) for i in range(1, 5)}  # 60,000
    pending = [
        PendingOrder("H5", OrderSide.BUY, OrderIntent.OPEN, 150, 100.0, "p1", stop=100.0)
    ]  # 15,000
    d = run(
        buy(), portfolio(holdings=held, pending=pending, buying_power=40_000), uncorrelated_market()
    )
    assert d.approved_qty == 50 and d.binding_limit == "gross_exposure"
    bp = d.check("buying_power")
    assert bp.observed["pending_cost"] == pytest.approx(15_000 * 1.005)


@pytest.mark.parametrize(("requested", "approved"), [(50, 50), (49, 49), (51, 50)])
def test_correlated_exposure(requested, approved):
    # 25% of 100,000 = 25,000; 20,000 held in a name with correlation 0.9 -> room 5,000 -> 50
    base = returns(1)
    mk = market({"AAA": sym(ret=base), "BBB": sym(ret=correlated(base, 0.9, 3))})
    d = run(buy(qty=requested), portfolio(holdings={"BBB": holding("BBB", 20_000)}), mk)
    assert d.approved and d.approved_qty == approved
    if requested > 50:
        assert d.binding_limit == "correlated_exposure"


@pytest.mark.parametrize(("rho", "in_cluster"), [(0.70, True), (0.69, False), (0.71, True)])
def test_correlation_threshold(rho, in_cluster):
    base = returns(1)
    mk = market({"AAA": sym(ret=base), "BBB": sym(ret=correlated(base, rho, 3))})
    d = run(buy(), portfolio(holdings={"BBB": holding("BBB", 25_000)}), mk)
    check = d.check("correlated_exposure")
    assert bool(check.observed["cluster"]) is in_cluster
    assert d.approved is (not in_cluster)  # 25,000 already uses the whole limit


def test_unmeasurable_correlation_counts_as_correlated():
    short = returns(2)
    short[:40] = np.nan  # 20 observations < 30 required
    mk = market({"AAA": sym(ret=returns(1)), "BBB": sym(ret=short)})
    d = run(buy(), portfolio(holdings={"BBB": holding("BBB", 25_000)}), mk)
    cluster = d.check("correlated_exposure").observed["cluster"]
    assert cluster == [{"symbol": "BBB", "correlation": None, "value": 25_000.0}]
    assert not d.approved and d.binding_limit == "correlated_exposure"


@pytest.mark.parametrize(("requested", "approved"), [(100, 100), (99, 99), (101, 100)])
def test_participation(requested, approved):
    # 1% of 10,000 average daily shares -> 100 shares. That is only $1M a day, so the
    # liquidity minimum is lowered for this test to isolate the participation limit.
    mk = market({"AAA": sym(price=100.0, adv=10_000.0, ret=returns(1))})
    engine = RiskEngine(RiskConfig(min_avg_dollar_volume=1_000_000), "sha")
    d = run(buy(qty=requested), mk=mk, engine=engine)
    assert d.approved and d.approved_qty == approved
    if requested > 100:
        assert d.binding_limit == "participation"


@pytest.mark.parametrize(("requested", "approved"), [(100, 100), (99, 99), (101, 100)])
def test_buying_power(requested, approved):
    # 10,050 / (100 x 1.005) = 100 shares
    d = run(buy(qty=requested), portfolio(buying_power=10_050.0, cash=10_050.0))
    assert d.approved and d.approved_qty == approved
    if requested > 100:
        assert d.binding_limit == "buying_power"


def test_no_room_in_a_sizing_limit_rejects():
    d = run(buy(), portfolio(buying_power=100.0))
    assert not d.approved and d.approved_qty == 0 and d.binding_limit == "buying_power"
    assert "no room" in d.check("buying_power").message


# -- gate limits ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("equity", "breach"), [(98_000.0, True), (98_001.0, False), (97_999.0, True)]
)
def test_daily_loss(equity, breach):
    pf = portfolio(equity, start_of_day_equity=100_000.0, peak_equity=100_000.0)
    d = run(buy(), pf)
    assert d.approved is not breach
    assert (d.halt is HaltReason.DAILY_LOSS) is breach
    assert d.check("daily_loss").passed is not breach
    exit_ = run(close(), replace(pf, holdings={"AAA": holding("AAA", 5_000)}))
    assert exit_.approved and exit_.check("daily_loss").passed  # exits stay allowed


@pytest.mark.parametrize(
    ("equity", "breach"), [(90_000.0, True), (90_001.0, False), (89_999.0, True)]
)
def test_drawdown(equity, breach):
    pf = portfolio(equity, start_of_day_equity=equity, peak_equity=100_000.0)
    d = run(buy(), pf)
    assert d.approved is not breach
    assert (d.halt is HaltReason.DRAWDOWN) is breach
    exit_ = run(close(), replace(pf, holdings={"AAA": holding("AAA", 5_000)}))
    assert exit_.approved and exit_.halt == d.halt


def test_drawdown_reported_over_daily_loss_when_both_reached():
    pf = portfolio(89_000.0, start_of_day_equity=95_000.0, peak_equity=100_000.0)
    assert run(buy(), pf).halt is HaltReason.DRAWDOWN
    assert ENGINE.loss_limits(pf) is HaltReason.DRAWDOWN
    assert ENGINE.loss_limits(portfolio()) is None


@pytest.mark.parametrize(("open_count", "ok"), [(9, True), (10, False), (11, False)])
def test_open_positions(open_count, ok):
    held = {f"H{i}": holding(f"H{i}", 1_000) for i in range(1, open_count + 1)}
    d = run(buy(), portfolio(holdings=held), uncorrelated_market(H11=sym(ret=returns(200))))
    assert d.approved is ok
    if not ok:
        assert d.binding_limit == "open_positions"


def test_pending_entries_count_as_positions():
    held = {f"H{i}": holding(f"H{i}", 1_000) for i in range(1, 10)}
    pending = [PendingOrder("H10", OrderSide.BUY, OrderIntent.OPEN, 1, 100.0, "p")]
    d = run(buy(), portfolio(holdings=held, pending=pending), uncorrelated_market())
    assert not d.approved and d.binding_limit == "open_positions"


@pytest.mark.parametrize(("orders", "ok"), [(19, True), (20, False), (21, False)])
def test_order_rate(orders, ok):
    pf = portfolio(orders_today=orders, holdings={"BBB": holding("BBB", 1_000)})
    assert run(buy(), pf).approved is ok
    exit_ = run(close("BBB"), pf, market({"BBB": sym(ret=returns(2))}))
    assert exit_.approved  # exits are exempt, though they count


@pytest.mark.parametrize(
    ("adv_dollar", "ok"), [(20_000_000.0, True), (19_999_999.0, False), (20_000_001.0, True)]
)
def test_liquidity(adv_dollar, ok):
    mk = market({"AAA": sym(price=100.0, adv=adv_dollar / 100.0, ret=returns(1))})
    d = run(buy(), mk=mk)
    assert d.check("liquidity").passed is ok
    assert d.approved is ok


def test_liquidity_needs_volume_history():
    mk = market(
        {"AAA": replace(sym(ret=returns(1)), avg_daily_volume=None, avg_dollar_volume=None)}
    )
    d = run(buy(), mk=mk)
    assert not d.approved and d.binding_limit == "liquidity"


@pytest.mark.parametrize(
    ("submit_at", "ok"),
    [
        (WINDOW[0], True),
        (WINDOW[0] - timedelta(seconds=1), False),
        (WINDOW[0] + timedelta(seconds=1), True),
        (WINDOW[1], True),
        (WINDOW[1] + timedelta(seconds=1), False),
        (WINDOW[1] - timedelta(seconds=1), True),
    ],
)
def test_market_hours(submit_at, ok):
    mk = market(submit_at=submit_at)
    assert run(buy(), mk=mk).check("market_hours").passed is ok


def test_no_session_blocks_everything():
    mk = market(session=False)
    pf = portfolio(holdings={"AAA": holding("AAA", 1_000)})
    for proposal in (buy(), close()):
        d = run(proposal, pf, mk)
        assert not d.approved and "market_hours" in d.failed


@pytest.mark.parametrize(
    ("symbol_market", "fragment"),
    [
        (None, "no price"),
        (sym(stale=True), "stale"),
        (sym(issues=("crossed_quote",)), "crossed_quote"),
        (sym(price=float("nan")), "not positive"),
        (sym(price=-1.0), "not positive"),
    ],
)
def test_data_freshness(symbol_market, fragment):
    mk = market({"AAA": symbol_market} if symbol_market else {"BBB": sym()})
    if symbol_market is None:
        mk = replace(mk, symbols={})
    d = run(buy(), mk=mk)
    assert not d.approved and fragment in d.check("data_freshness").message


def test_price_from_the_future_is_refused():
    snap = PriceSnapshot(100.0, NOW + timedelta(seconds=1), "quote")
    mk = market({"AAA": replace(sym(ret=returns(1)), price=snap)})
    assert not run(buy(), mk=mk).check("data_freshness").passed


def test_stale_data_blocks_exits_too():
    pf = portfolio(holdings={"AAA": holding("AAA", 1_000)})
    d = run(close(), pf, market({"AAA": sym(stale=True)}))
    assert not d.approved and d.binding_limit == "data_freshness"


@pytest.mark.parametrize(
    ("proposal_kwargs", "pf_kwargs", "fragment"),
    [
        ({"key": "used"}, {"used_keys": frozenset({"used"})}, "already used"),
        (
            {"key": "p"},
            {"pending": [PendingOrder("ZZZ", OrderSide.BUY, OrderIntent.OPEN, 1, 1.0, "p")]},
            "already used",
        ),
        (
            {},
            {"pending": [PendingOrder("AAA", OrderSide.BUY, OrderIntent.OPEN, 1, 1.0, "other")]},
            "already pending",
        ),
        ({}, {"holdings": {"AAA": Holding("AAA", 10, 100.0, 100.0)}}, "already open"),
    ],
)
def test_duplicate_orders(proposal_kwargs, pf_kwargs, fragment):
    d = run(buy(**proposal_kwargs), portfolio(**pf_kwargs))
    assert not d.approved and fragment in d.check("duplicate_order").message


def test_kill_switch_blocks_entries_and_exits():
    controls = ControlState(kill_switch=True, kill_switch_reason="manual")
    pf = portfolio(holdings={"AAA": holding("AAA", 1_000)})
    for proposal in (buy(), close()):
        d = run(proposal, pf, controls=controls)
        assert not d.approved and d.binding_limit == "kill_switch"


def test_halt_blocks_entries_but_not_exits():
    controls = ControlState(halted=True, halt_reason="daily_loss")
    pf = portfolio(holdings={"AAA": holding("AAA", 1_000)})
    assert (
        run(
            buy(key="x", symbol="BBB"), pf, market({"BBB": sym(ret=returns(3))}), controls
        ).binding_limit
        == "trading_halt"
    )
    exit_ = run(close(), pf, controls=controls)
    assert exit_.approved and exit_.approved_qty == 10


# -- stop-loss, shorting, validity ------------------------------------------------------


@pytest.mark.parametrize(
    ("stop", "market_price", "ok"),
    [
        (None, 100.0, False),
        (100.0, 100.0, False),
        (101.0, 100.0, False),
        (99.0, 98.5, False),
        (99.0, 100.0, True),
    ],
)
def test_stop_loss(stop, market_price, ok):
    mk = market({"AAA": sym(price=market_price, ret=returns(1))})
    d = run(buy(stop=stop, price=100.0), mk=mk)
    assert d.check("stop_loss").passed is ok
    assert d.approved is ok


def test_stop_loss_optional_when_configured():
    engine = RiskEngine(RiskConfig(require_stop_loss=False), "sha")
    d = run(buy(stop=None), engine=engine)
    assert d.approved and d.approved_qty == 100  # position size caps it
    assert [c.name for c in d.checks if c.name == "risk_per_trade"] == []


def test_short_selling_disabled_by_default_and_symmetric_when_enabled():
    short = replace(buy(stop=101.0), side=OrderSide.SELL)
    d = run(short)
    assert not d.approved and d.binding_limit == "short_selling"
    engine = RiskEngine(RiskConfig(allow_short=True), "sha")
    d = run(short, engine=engine)
    assert d.approved and d.approved_qty == 100  # $1 risk -> 500 by risk; 100 by position
    assert not run(replace(short, stop=99.0), engine=engine).approved  # stop on the wrong side


@pytest.mark.parametrize(
    "kwargs",
    [
        {"qty": 0},
        {"price": 0.0},
        {"price": float("inf")},
        {"target": 99.0},
        {"key": ""},
        {"symbol": ""},
    ],
)
def test_invalid_orders(kwargs):
    d = run(buy(**kwargs))
    assert not d.approved and "order_valid" in d.failed


def test_unusable_portfolio_blocks_entries_not_exits():
    pf = portfolio(
        0.0,
        cash=0.0,
        buying_power=0.0,
        start_of_day_equity=0.0,
        peak_equity=0.0,
        holdings={"AAA": holding("AAA", 1_000)},
    )
    assert (
        run(buy(symbol="BBB"), pf, market({"BBB": sym(ret=returns(3))})).binding_limit
        == "portfolio_state"
    )
    assert run(close(), pf).approved


# -- reduce-only orders ---------------------------------------------------------------


def test_close_orders():
    pf = portfolio(holdings={"AAA": Holding("AAA", 30, 90.0, 100.0)})
    full = run(close(), pf)
    assert full.approved and full.approved_qty == 30 and full.binding_limit == "close_position"
    partial = run(close(qty=10), pf)
    assert partial.approved_qty == 10 and partial.binding_limit == "requested"
    capped = run(close(qty=50), pf)
    assert capped.approved_qty == 30  # never more than held: no accidental short
    assert not run(close(side=OrderSide.BUY), pf).approved  # buying does not reduce a long
    assert not run(close("ZZZ"), pf, market({"ZZZ": sym()})).approved  # nothing to close
    short_pf = portfolio(holdings={"AAA": Holding("AAA", -30, 100.0, 100.0)})
    assert run(close(side=OrderSide.BUY), short_pf).approved_qty == 30


# -- property: an approval never exceeds any limit --------------------------------------


def test_random_approvals_never_exceed_limits():
    rng = np.random.default_rng(11)
    cfg = RiskConfig()
    approvals = 0
    for i in range(400):
        equity = float(rng.uniform(5_000, 2_000_000))
        price = float(rng.uniform(5, 800))
        stop = price * float(rng.uniform(0.85, 0.999))
        adv = float(rng.uniform(1e4, 5e7))
        n_hold = int(rng.integers(0, 6))
        held = {
            f"H{j}": Holding(f"H{j}", int(rng.integers(1, 200)), 50.0, float(rng.uniform(10, 300)))
            for j in range(n_hold)
        }
        symbols = {"AAA": sym(price, adv, returns(i))}
        for j in range(n_hold):
            symbols[f"H{j}"] = sym(ret=returns(1000 + i * 10 + j))
        bp = float(rng.uniform(0, equity))
        pf = portfolio(equity, buying_power=bp, cash=bp, holdings=held)
        req = int(rng.integers(1, 5000)) if rng.random() < 0.5 else None
        d = run(buy(qty=req, stop=stop, price=price), pf, market(symbols))
        if not d.approved:
            assert d.approved_qty == 0
            continue
        approvals += 1
        q = d.approved_qty
        assert q * abs(price - stop) <= equity * cfg.max_risk_per_trade_pct * (1 + 1e-9)
        assert q * price <= equity * cfg.max_position_pct * (1 + 1e-9)
        assert q * price + pf.gross_exposure <= equity * cfg.max_gross_exposure_pct * (1 + 1e-9)
        assert q <= cfg.max_participation_of_adv * adv + 1e-6
        assert q * price * (1 + cfg.buying_power_buffer_pct) <= bp * (1 + 1e-9)
        cluster = d.check("correlated_exposure").observed["cluster_value"]
        assert q * price + cluster <= equity * cfg.max_correlated_exposure_pct * (1 + 1e-9)
        if req is not None:
            assert q <= req
    assert approvals > 50
