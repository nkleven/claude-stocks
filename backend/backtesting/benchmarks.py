"""Buy-and-hold benchmarks simulated with the same costs as the strategy.

Capital is split equally across the symbols that have a bar on the first
session; each is bought at that session's open (market order: half-spread,
slippage, impact, commission), held without rebalancing, marked at every close
and sold at the final close with costs. A missing bar keeps the last close.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date

from backend.backtesting.costs import CostModel
from backend.backtesting.engine import Backtester, EquityPoint


@dataclass
class BenchmarkResult:
    name: str
    symbols: list[str]
    initial_capital: float
    equity: list[EquityPoint] = field(default_factory=list)
    excluded: list[str] = field(default_factory=list)


def buy_and_hold(
    bt: Backtester, name: str, symbols: Sequence[str], sessions: Sequence[date]
) -> BenchmarkResult | None:
    """None when no symbol can be bought on the first session."""
    market, costs = bt.market, bt.costs
    first = sessions[0]
    prior = bt.calendar.previous_session(first)
    held: dict[str, tuple[int, float, float]] = {}  # symbol -> (qty, last close, adv)
    usable = [s for s in symbols if market.bar(s, first) is not None]
    excluded = [s for s in symbols if s not in usable]
    if not usable:
        return None
    cash = bt.initial_capital
    budget = bt.initial_capital / len(usable)
    for symbol in usable:
        bar = market.bar(symbol, first)
        adv = market.adv.get(symbol, {}).get(prior)
        if adv is None or not math.isfinite(adv) or adv <= 0:
            adv = None
        qty = _affordable(costs, bar.open, budget, adv)
        if qty < 1:
            excluded.append(symbol)
            continue
        fill = _buy(costs, bar.open, qty, adv)
        cash -= qty * fill[0] + fill[1]
        held[symbol] = (qty, bar.open, adv or 0.0)
    result = BenchmarkResult(name, list(held), bt.initial_capital, excluded=excluded)
    for i, d in enumerate(sessions):
        value = 0.0
        for symbol, (qty, last, adv) in list(held.items()):
            bar = market.bar(symbol, d)
            if bar is not None:
                last = bar.close
                held[symbol] = (qty, last, adv)
            value += qty * last
        if i == len(sessions) - 1:
            for qty, last, adv in held.values():
                price = last * (1 - _bps(costs, qty, adv) * 1e-4)
                cash += qty * price - costs.commission(qty, price)
            result.equity.append(EquityPoint(d, cash, cash, 0.0, 0))
        else:
            result.equity.append(EquityPoint(d, cash + value, cash, value, len(held)))
    return result


def _bps(costs: CostModel, qty: int, adv: float | None) -> float:
    if adv:
        return costs.market_bps(qty, adv)
    return costs.config.half_spread_bps + costs.config.slippage_bps


def _buy(costs: CostModel, reference: float, qty: int, adv: float | None) -> tuple[float, float]:
    price = reference * (1 + _bps(costs, qty, adv) * 1e-4)
    return price, costs.commission(qty, price)


def _affordable(costs: CostModel, reference: float, budget: float, adv: float | None) -> int:
    qty = math.floor(budget / reference)
    while qty > 0:
        price, commission = _buy(costs, reference, qty, adv)
        if qty * price + commission <= budget:
            return qty
        qty = min(qty - 1, math.floor((budget - commission) / price))
    return 0
