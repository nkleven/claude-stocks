"""What every published backtest figure must carry: assumptions, data provenance
and costs. ``assumptions`` produces the plain-language list stored with each
result and shown by the API and CLI next to any metric.
"""

from __future__ import annotations

import hashlib
import math
from collections.abc import Mapping
from typing import Any

import numpy as np
import pandas as pd

from backend.backtesting.costs import CostModel
from backend.backtesting.engine import HaltPolicy
from backend.core.config import RiskConfig
from backend.core.enums import Adjustment

SYNTHETIC_PROVIDER_PREFIXES = ("synthetic",)
SYNTHETIC_WARNING = (
    "COMPUTED ON SYNTHETIC TEST DATA: these figures are not market results and say "
    "nothing about how the strategy would have performed."
)


def is_synthetic(providers: Mapping[str, int]) -> bool:
    return any(p.lower().startswith(SYNTHETIC_PROVIDER_PREFIXES) for p in providers)


def assumptions(
    *,
    costs: CostModel,
    risk: RiskConfig,
    halts: HaltPolicy,
    adjustment: Adjustment,
    initial_capital: float,
    risk_free_rate: float,
    allow_short: bool,
    synthetic: bool,
) -> list[str]:
    c = costs.config
    items = []
    if synthetic:
        items.append(SYNTHETIC_WARNING)
    items += [
        "Decisions use only bars available at each session's close; orders fill at the "
        "next session's open, never at the close that produced the signal.",
        f"Market orders pay {c.half_spread_bps:g} bps half-spread + {c.slippage_bps:g} bps "
        f"slippage + {c.impact_coefficient_bps:g} bps x sqrt(shares / "
        f"{risk.liquidity_lookback_days}-day "
        f"average volume); commission max(${c.commission_min_per_order:g}, "
        f"${c.commission_per_share:g}/share + {c.commission_pct:g} x notional). These are "
        "estimates, not measured costs.",
        "Stops fill at the stop price less costs, or at the open when the price gaps through "
        "the stop. Targets fill at the target only when the high exceeds it by the "
        "half-spread, with no price improvement on gaps. When one bar reaches both, the stop "
        "is assumed to have been hit first.",
        "Entries are cancelled when the next open is already at or beyond the stop or target, "
        "or the symbol has no bar that day.",
        "Every order, entry or exit, passes the same risk engine as live trading, with the "
        "portfolio as it stands at the decision time. Pending exits free capacity only once "
        "they fill.",
        f"Limits: {risk.max_risk_per_trade_pct:.2%} of equity at risk per trade (entry to stop); "
        f"at most {risk.max_position_pct:.0%} of equity per position, "
        f"{risk.max_gross_exposure_pct:.0%} gross exposure, "
        f"{risk.max_correlated_exposure_pct:.0%} in positions whose "
        f"{risk.correlation_lookback_days}-session return correlation is at least "
        f"{risk.correlation_threshold:.2f} (a correlation "
        f"that cannot be measured counts as correlated), "
        f"{risk.max_open_positions} open positions, "
        f"{risk.max_orders_per_day} orders per session (exits exempt) and "
        f"{risk.max_participation_of_adv:.0%} of average daily volume per order; minimum average "
        f"dollar volume ${risk.min_avg_dollar_volume:,.0f}; buying power is cash with a "
        f"{risk.buying_power_buffer_pct:.1%} buffer; whole shares; no leverage.",
        f"A {risk.max_daily_loss_pct:.0%} daily loss (close to close) or a "
        f"{risk.max_drawdown_pct:.0%} drawdown from the high-water mark halts new entries; exits "
        "continue. A backtest has no administrator: the daily-loss halt is "
        + (
            "reset at the next session"
            if halts.daily_loss_reset == "next_session"
            else "never reset"
        )
        + " and the drawdown halt is "
        + (
            "reset at the next session with the high-water mark re-based"
            if halts.drawdown_reset == "next_session"
            else "never reset"
        )
        + " (backtest.daily_loss_halt_reset, backtest.drawdown_halt_reset).",
        "Losses are measured at the close (daily bars): an intraday breach that recovers by the "
        "close does not halt. Orders are market-on-open, so the configured intraday trading window "
        "and the kill switch (a manual control) do not apply in backtests.",
        "Long only: SELL signals close held positions"
        + (
            "; risk.allow_short is enabled but short positions are not simulated."
            if allow_short
            else "; shorting is not simulated."
        ),
        f"Prices are '{adjustment.value}'-adjusted: returns include corporate actions, but "
        "price levels before later splits or dividends differ from the prices actually "
        "traded, so per-share commissions are approximate.",
        "The universe is a static list of current symbols: companies that were delisted or "
        "dropped out are missing, which biases results upward (survivorship bias).",
        "Positions still open at the end are sold at the final close, with costs.",
        f"Initial capital ${initial_capital:,.0f}; Sharpe and Sortino use a risk-free rate "
        f"of {risk_free_rate:.2%}; 252 sessions per year.",
        "A backtest is not a forecast: past simulated performance does not predict future results.",
    ]
    return items


def data_fingerprint(frames: Mapping[str, pd.DataFrame]) -> str:
    """SHA-256 over every bar used (symbol, timestamp, OHLCV, availability)."""
    h = hashlib.sha256()
    for symbol in sorted(frames):
        frame = frames[symbol]
        h.update(symbol.encode() + b"\0")
        if len(frame) == 0:
            continue
        h.update(pd.DatetimeIndex(frame.index).as_unit("ns").asi8.tobytes())
        for column in ("open", "high", "low", "close", "volume"):
            h.update(frame[column].to_numpy(dtype=np.float64).tobytes())
        available = pd.DatetimeIndex(pd.to_datetime(frame["available_at"], utc=True))
        h.update(available.as_unit("ns").asi8.tobytes())
    return h.hexdigest()


def json_safe(value: Any) -> Any:
    """Recursively replace NaN/inf with None and numpy scalars with Python ones."""
    if isinstance(value, Mapping):
        return {str(k): json_safe(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [json_safe(v) for v in value]
    if isinstance(value, np.generic):
        value = value.item()
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value
