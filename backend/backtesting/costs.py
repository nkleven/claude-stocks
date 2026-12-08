"""Simulated trading costs: commission, half-spread, slippage and market impact.

All functions are pure. Prices move against the trader: a market buy fills
above the reference price and a market sell below it. Limit orders (targets)
fill at their limit price and pay commission only, because the engine already
requires the market to trade through the limit by the half-spread.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from backend.core.config import CostConfig

BPS = 1e-4


def modeled_round_trip_cost(
    config: CostConfig, qty: int, entry_price: float, exit_price: float
) -> float:
    """Conservative paper-ledger estimate; no additional impact without known ADV."""
    model = CostModel(config)
    return sum(
        model.commission(abs(qty), price)
        + abs(qty) * price * (config.half_spread_bps + config.slippage_bps) * BPS
        for price in (entry_price, exit_price)
    )


@dataclass(frozen=True)
class Fill:
    """A simulated execution: price per share and commission for the order."""

    price: float
    commission: float
    cost_vs_reference: float  # spread + slippage + impact paid, in currency (>= 0)


class CostModel:
    def __init__(self, config: CostConfig):
        self.config = config

    def impact_bps(self, shares: float, adv_shares: float) -> float:
        """Square-root market impact for an order of ``shares`` given average daily volume."""
        if shares <= 0:
            return 0.0
        if not adv_shares > 0:
            raise ValueError("average daily volume must be positive to estimate impact")
        return self.config.impact_coefficient_bps * math.sqrt(shares / adv_shares)

    def market_bps(self, shares: float, adv_shares: float) -> float:
        """Total adverse price move for a market order, in basis points."""
        c = self.config
        return c.half_spread_bps + c.slippage_bps + self.impact_bps(shares, adv_shares)

    def commission(self, shares: float, price: float) -> float:
        if shares <= 0:
            return 0.0
        c = self.config
        return max(
            c.commission_min_per_order,
            c.commission_per_share * shares + c.commission_pct * shares * price,
        )

    def market_buy(self, reference: float, shares: float, adv_shares: float) -> Fill:
        price = reference * (1 + self.market_bps(shares, adv_shares) * BPS)
        return Fill(price, self.commission(shares, price), (price - reference) * shares)

    def market_sell(self, reference: float, shares: float, adv_shares: float) -> Fill:
        price = reference * (1 - self.market_bps(shares, adv_shares) * BPS)
        return Fill(price, self.commission(shares, price), (reference - price) * shares)

    def limit_sell(self, limit: float, shares: float) -> Fill:
        return Fill(limit, self.commission(shares, limit), 0.0)

    def limit_trigger(self, limit: float) -> float:
        """High a bar must reach for a sell limit at ``limit`` to count as filled."""
        return limit * (1 + self.config.half_spread_bps * BPS)

    def describe(self) -> dict[str, float | str]:
        c = self.config
        return {
            **c.model_dump(),
            "model": (
                "market orders: half-spread + slippage + impact_coefficient_bps x "
                "sqrt(shares / ADV); limit orders: limit price, commission only; "
                "commission = max(min per order, per share x shares + pct x notional)"
            ),
        }
