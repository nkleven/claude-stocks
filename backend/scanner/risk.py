"""Analysis-only reference account sizing via the independent risk engine.

No RiskService, approvals, brokerage account, or submission gateway is reachable.
The hypothetical next-session time is explicit: this is not execution approval.
"""

from __future__ import annotations

import math
from datetime import datetime, timedelta
from typing import Any

from backend.core.calendar import TradingCalendar
from backend.core.config import RiskConfig, ScannerConfig
from backend.risk.engine import RiskEngine
from backend.risk.models import (
    ControlState,
    MarketState,
    OrderIntent,
    OrderProposal,
    OrderSide,
    PortfolioState,
    PriceSnapshot,
    SymbolMarket,
)


def preview(
    symbol: str,
    entry: float,
    stop: float,
    target: float,
    metrics: dict[str, Any],
    cfg: ScannerConfig,
    risk_cfg: RiskConfig,
    as_of: datetime,
    calendar: TradingCalendar,
    regime: dict[str, Any] | None,
    config_hash: str,
) -> dict[str, Any]:
    if (
        not all(math.isfinite(v) and v > 0 for v in (entry, stop, target))
        or not stop < entry < target
    ):
        return {"eligible": False, "reasons": ["invalid long-only trade levels"], "shares": 0}
    spread = metrics.get("spread_pct")
    cost_pct = cfg.slippage_pct + (spread if spread is not None else cfg.max_spread_pct) / 2
    effective_entry = entry * (1 + cost_pct)
    effective_stop = stop * (1 - cost_pct)
    per_share = effective_entry - effective_stop
    effective_rr = (target * (1 - cost_pct) - effective_entry) / per_share
    equity = cfg.reference_equity
    next_day = calendar.next_session(calendar.local_date(as_of))
    session = calendar.session(next_day)
    hypothetical = session.open + timedelta(minutes=15)
    portfolio = PortfolioState(
        as_of=as_of,
        equity=equity,
        cash=equity,
        buying_power=equity,
        start_of_day_equity=equity,
        peak_equity=equity,
    )
    market = MarketState(
        submit_at=hypothetical,
        session_open=session.open,
        session_close=session.close,
        window_start=hypothetical,
        window_end=session.close,
        symbols={
            symbol: SymbolMarket(
                price=PriceSnapshot(effective_entry, as_of, "daily_bar"),
                avg_daily_volume=metrics.get("avg_volume"),
                avg_dollar_volume=metrics.get("avg_dollar_volume"),
            )
        },
        regime=regime.get("regime") if regime else None,
        regime_allows_entries=regime.get("allow_new_entries", True) if regime else True,
        regime_exposure_multiplier=regime.get("exposure_multiplier", 1) if regime else 1,
    )
    decision = RiskEngine(risk_cfg, config_hash).evaluate(
        OrderProposal(
            symbol,
            OrderSide.BUY,
            OrderIntent.OPEN,
            effective_entry,
            f"scanner-preview:{symbol}:{as_of.isoformat()}",
            as_of,
            stop=effective_stop,
            target=target,
        ),
        portfolio,
        market,
        ControlState(),
    )
    qty = decision.approved_qty
    reasons = list(decision.reasons)
    rr = (target - entry) / (entry - stop)
    if rr + 1e-8 < cfg.min_reward_risk or effective_rr <= 0:
        reasons.append("reward/risk below scanner minimum or non-positive after costs")
        qty = 0
    return {
        "eligible": decision.approved and not reasons,
        "basis": "hypothetical_empty_reference_account",
        "execution_approved": False,
        "hypothetical_submission_at": hypothetical.isoformat(),
        "reference_equity": equity,
        "entry": entry,
        "stop": stop,
        "target": target,
        "second_target": None,
        "risk_per_share": entry - stop,
        "cost_adjusted_risk_per_share": per_share,
        "effective_entry": effective_entry,
        "effective_stop": effective_stop,
        "cost_allowance_pct": cost_pct,
        "max_dollar_risk": equity * risk_cfg.max_risk_per_trade_pct,
        "max_shares_risk": math.floor(equity * risk_cfg.max_risk_per_trade_pct / per_share),
        "max_shares_exposure": math.floor(equity * risk_cfg.max_position_pct / effective_entry),
        "shares": qty,
        "position_value": qty * effective_entry,
        "dollar_risk": qty * per_share,
        "risk_pct": qty * per_share / equity,
        "risk_reward": rr,
        "effective_reward_risk": effective_rr,
        "binding_limit": decision.binding_limit,
        "reasons": reasons,
        "checks": [c.to_dict() for c in decision.checks],
        "limits": risk_cfg.model_dump(mode="json"),
        "warnings": [
            "Each candidate is sized independently, not as a combined portfolio.",
            "Current holdings, account losses and controls must be rechecked before trading.",
            "Stops do not guarantee execution prices; overnight gaps can exceed modeled risk.",
            "Historical completed daily prices; not a live quote or order authorization.",
        ],
    }
