"""Performance metrics computed from a daily equity curve and closed trades.

Conventions: daily returns are close-to-close changes of equity, the first one
measured from the initial capital; 252 sessions per year; volatility and Sharpe
use the sample standard deviation (ddof=1); Sortino uses downside deviation
relative to the risk-free rate; drawdowns are measured from the running peak
including the initial capital. A ratio whose denominator is zero is ``None``.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from typing import Any

import numpy as np

from backend.backtesting.engine import EquityPoint, Trade, equity_returns

TRADING_DAYS = 252


def _none_if_nan(x: float) -> float | None:
    return float(x) if math.isfinite(x) else None


def daily_risk_free(annual_rate: float) -> float:
    return (1.0 + annual_rate) ** (1.0 / TRADING_DAYS) - 1.0


def return_metrics(
    initial_capital: float, values: Sequence[float], risk_free_rate: float = 0.0
) -> dict[str, Any]:
    """Return, risk and drawdown statistics of an equity series (one value per session)."""
    equity = np.array([initial_capital, *values], dtype=float)
    r = equity[1:] / equity[:-1] - 1.0
    n = len(r)
    total = equity[-1] / initial_capital - 1.0
    years = n / TRADING_DAYS
    cagr = (1.0 + total) ** (1.0 / years) - 1.0 if n and total > -1 else (-1.0 if n else None)
    excess = r - daily_risk_free(risk_free_rate)
    vol = sharpe = sortino = None
    if n >= 2:
        sd = float(np.std(r, ddof=1))
        vol = sd * math.sqrt(TRADING_DAYS)
        sd_ex = float(np.std(excess, ddof=1))
        if sd_ex > 1e-15:
            sharpe = float(np.mean(excess)) / sd_ex * math.sqrt(TRADING_DAYS)
        downside = math.sqrt(float(np.mean(np.minimum(excess, 0.0) ** 2)))
        if downside > 1e-15:
            sortino = float(np.mean(excess)) / downside * math.sqrt(TRADING_DAYS)
    peak = np.maximum.accumulate(equity)
    drawdown = 1.0 - equity / peak
    max_dd = float(drawdown.max()) if len(drawdown) else 0.0
    longest = current = 0
    for dd in drawdown[1:]:
        current = current + 1 if dd > 1e-12 else 0
        longest = max(longest, current)
    return {
        "sessions": n,
        "final_equity": float(equity[-1]),
        "total_return": float(total),
        "cagr": _none_if_nan(cagr) if cagr is not None else None,
        "volatility": vol,
        "sharpe": sharpe,
        "sortino": sortino,
        "max_drawdown": max_dd,
        "max_drawdown_sessions": longest,
    }


def trade_metrics(trades: Sequence[Trade]) -> dict[str, Any]:
    nets = np.array([t.net_pnl for t in trades], dtype=float)
    rets = np.array([t.return_pct for t in trades], dtype=float)
    wins, losses = nets[nets > 0], nets[nets <= 0]
    gross_loss = float(-losses.sum())
    n = len(trades)
    return {
        "trades": n,
        "wins": len(wins),
        "losses": len(losses),
        "win_rate": float(len(wins) / n) if n else None,
        "profit_factor": float(wins.sum() / gross_loss) if gross_loss > 0 else None,
        "avg_win": float(wins.mean()) if len(wins) else None,
        "avg_loss": float(losses.mean()) if len(losses) else None,
        "expectancy": float(nets.mean()) if n else None,
        "avg_trade_return": float(rets.mean()) if n else None,
        "best_trade_return": float(rets.max()) if n else None,
        "worst_trade_return": float(rets.min()) if n else None,
        "avg_bars_held": float(np.mean([t.bars_held for t in trades])) if n else None,
        "total_commission": float(sum(t.commission for t in trades)),
        "total_slippage_cost": float(sum(t.slippage_cost for t in trades)),
        "net_pnl": float(nets.sum()),
    }


def exposure_metrics(points: Sequence[EquityPoint]) -> dict[str, Any]:
    if not points:
        return {"time_in_market": None, "avg_gross_exposure": None, "max_positions": 0}
    invested = [p.positions > 0 for p in points]
    gross = [p.gross_exposure / p.equity if p.equity > 0 else 0.0 for p in points]
    return {
        "time_in_market": float(np.mean(invested)),
        "avg_gross_exposure": float(np.mean(gross)),
        "max_positions": int(max(p.positions for p in points)),
    }


def performance(
    initial_capital: float,
    points: Sequence[EquityPoint],
    trades: Sequence[Trade],
    risk_free_rate: float = 0.0,
) -> dict[str, Any]:
    return {
        **return_metrics(initial_capital, [p.equity for p in points], risk_free_rate),
        **trade_metrics(trades),
        **exposure_metrics(points),
    }


def relative_metrics(
    initial_capital: float,
    points: Sequence[EquityPoint],
    benchmark_capital: float,
    benchmark_points: Sequence[EquityPoint],
) -> dict[str, Any]:
    """Excess return, beta and correlation versus a benchmark over the same sessions."""
    r = equity_returns(initial_capital, points)
    b = equity_returns(benchmark_capital, benchmark_points)
    if len(r) != len(b):
        raise ValueError("strategy and benchmark must cover the same sessions")
    total = points[-1].equity / initial_capital - 1.0
    bench_total = benchmark_points[-1].equity / benchmark_capital - 1.0
    beta = corr = None
    if len(r) >= 2:
        var_b = float(np.var(b, ddof=1))
        if var_b > 1e-15:
            beta = float(np.cov(r, b, ddof=1)[0, 1] / var_b)
            if float(np.std(r, ddof=1)) > 1e-15:
                corr = float(np.corrcoef(r, b)[0, 1])
    return {"excess_return": float(total - bench_total), "beta": beta, "correlation": corr}
