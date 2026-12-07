"""Inputs and outputs of the risk engine.

Everything here is a frozen value object. The engine reads them and returns a
``RiskDecision``; it never changes them, holds no state between calls and does
no I/O, so a decision depends only on what is passed in.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from enum import StrEnum
from typing import Any

import numpy as np

from backend.core.enums import OrderIntent, OrderSide

__all__ = [
    "CheckResult",
    "ControlState",
    "HaltReason",
    "Holding",
    "MarketState",
    "OrderIntent",
    "OrderProposal",
    "OrderSide",
    "PendingOrder",
    "PortfolioState",
    "PriceSnapshot",
    "RiskDecision",
    "SymbolMarket",
]


class HaltReason(StrEnum):
    DAILY_LOSS = "daily_loss"
    DRAWDOWN = "drawdown"


@dataclass(frozen=True)
class OrderProposal:
    """What a strategy (or a person) would like to do. Not an order."""

    symbol: str
    side: OrderSide
    intent: OrderIntent
    reference_price: float  # the price the proposal was made at (e.g. the signal's entry)
    idempotency_key: str
    decided_at: datetime
    stop: float | None = None
    target: float | None = None
    requested_qty: int | None = None  # None: the engine sizes the order
    strategy: str | None = None
    signal_id: int | None = None

    @property
    def opens_short(self) -> bool:
        return self.intent is OrderIntent.OPEN and self.side is OrderSide.SELL


@dataclass(frozen=True)
class Holding:
    symbol: str
    qty: int  # signed: positive long, negative short
    avg_price: float
    market_price: float
    stop: float | None = None  # the active protective stop, if known

    @property
    def open_risk(self) -> float | None:
        """Loss if the stop filled at its price; None when no stop is known."""
        if self.stop is None or not math.isfinite(self.stop) or self.qty == 0:
            return None
        return max(0.0, (self.market_price - self.stop) * self.qty)

    @property
    def market_value(self) -> float:
        return abs(self.qty) * self.market_price


@dataclass(frozen=True)
class PendingOrder:
    """An order accepted earlier and not yet filled or cancelled."""

    symbol: str
    side: OrderSide
    intent: OrderIntent
    qty: int
    price: float
    idempotency_key: str
    stop: float | None = None

    @property
    def value(self) -> float:
        return self.qty * self.price


@dataclass(frozen=True)
class PortfolioState:
    as_of: datetime
    equity: float
    cash: float
    buying_power: float
    start_of_day_equity: float  # the reference for the daily-loss limit
    peak_equity: float  # the high-water mark for the drawdown limit
    holdings: Mapping[str, Holding] = field(default_factory=dict)
    pending: Sequence[PendingOrder] = ()
    orders_today: int = 0
    used_keys: frozenset[str] = frozenset()  # idempotency keys already submitted

    def holding(self, symbol: str) -> Holding | None:
        h = self.holdings.get(symbol)
        return h if h is not None and h.qty != 0 else None

    @property
    def gross_exposure(self) -> float:
        return sum(h.market_value for h in self.holdings.values() if h.qty != 0)


@dataclass(frozen=True)
class PriceSnapshot:
    """The latest price the decision may use, already judged for freshness by the
    data-quality rules (quotes by age, bars by sessions behind)."""

    price: float
    ts: datetime
    source: str  # quote | daily_bar | intraday_bar
    stale: bool = False
    reason: str = "fresh"

    @property
    def valid(self) -> bool:
        return math.isfinite(self.price) and self.price > 0


@dataclass(frozen=True)
class SymbolMarket:
    price: PriceSnapshot | None = None
    avg_daily_volume: float | None = None  # shares
    avg_dollar_volume: float | None = None
    # Daily returns aligned with MarketState.return_dates (NaN where missing).
    returns: np.ndarray | None = None
    issues: tuple[str, ...] = ()  # blocking data issues, e.g. "halted", "crossed_quote"


@dataclass(frozen=True)
class MarketState:
    submit_at: datetime  # when the order would reach the market
    session_open: datetime | None  # the session that order would trade in
    session_close: datetime | None
    window_start: datetime | None  # the permitted trading window in that session
    window_end: datetime | None
    symbols: Mapping[str, SymbolMarket] = field(default_factory=dict)
    return_dates: tuple[date, ...] = ()
    # Sector of each symbol, where known (unknown sectors are grouped together).
    sectors: Mapping[str, str] = field(default_factory=dict)
    # Market regime and the human-configured policy for it. The policy can only
    # block entries or shrink the gross-exposure limit; None means not evaluated.
    regime: str | None = None
    regime_allows_entries: bool = True
    regime_exposure_multiplier: float = 1.0

    def symbol(self, symbol: str) -> SymbolMarket:
        return self.symbols.get(symbol) or SymbolMarket()


@dataclass(frozen=True)
class ControlState:
    """Persistent switches owned by people, not by the engine."""

    kill_switch: bool = False
    kill_switch_reason: str | None = None
    halted: bool = False
    halt_reason: str | None = None


@dataclass(frozen=True)
class CheckResult:
    name: str
    passed: bool
    message: str
    observed: Mapping[str, Any] = field(default_factory=dict)
    limit: Mapping[str, Any] = field(default_factory=dict)
    max_qty: int | None = None  # sizing checks: the most shares this limit allows

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "passed": self.passed,
            "message": self.message,
            "observed": dict(self.observed),
            "limit": dict(self.limit),
            "max_qty": self.max_qty,
        }


@dataclass(frozen=True)
class RiskDecision:
    proposal: OrderProposal
    approved: bool
    approved_qty: int
    binding_limit: str | None  # the check that set the size, or the first that failed
    checks: tuple[CheckResult, ...]
    halt: HaltReason | None  # a daily-loss or drawdown limit was reached
    config_sha256: str
    market_price: float | None

    @property
    def reasons(self) -> list[str]:
        return [c.message for c in self.checks if not c.passed]

    @property
    def failed(self) -> list[str]:
        return [c.name for c in self.checks if not c.passed]

    def check(self, name: str) -> CheckResult:
        for c in self.checks:
            if c.name == name:
                return c
        raise KeyError(name)
