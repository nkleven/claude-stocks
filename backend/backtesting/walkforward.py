"""Walk-forward evaluation with explicit rejection rules.

The backtest range is cut into rolling windows: ``train_sessions`` in-sample
sessions followed by ``test_sessions`` out-of-sample sessions, stepping forward
by the test length so test windows do not overlap. In every window each
parameter combination is simulated on the training sessions; the best one by
the selection metric (among combinations with at least ``min_train_trades``
trades) is then simulated, unchanged, on the following test sessions. Each
simulation starts flat with the initial capital and closes everything at its
last session.

Out-of-sample results are chained into one equity curve and judged by the
rejection rules. A strategy that is *not rejected* has merely survived these
tests; it is not shown to be profitable, and nothing is enabled automatically.
Every combination evaluated counts as a trial, so the number of trials is
recorded to keep multiple testing visible.
"""

from __future__ import annotations

import itertools
import math
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from pydantic import ValidationError

from backend.backtesting.engine import Backtester, EquityPoint, Trade
from backend.backtesting.metrics import performance, return_metrics, trade_metrics
from backend.core.config import WalkForwardConfig, WalkForwardRejection
from backend.strategies.base import Strategy


@dataclass(frozen=True)
class Window:
    index: int
    train: list[date]
    test: list[date]


def make_windows(sessions: Sequence[date], train: int, test: int) -> list[Window]:
    windows = []
    k = 0
    while k * test + train + test <= len(sessions):
        start = k * test
        windows.append(
            Window(
                k,
                list(sessions[start : start + train]),
                list(sessions[start + train : start + train + test]),
            )
        )
        k += 1
    return windows


def parameter_sets(
    strategy_cls: type[Strategy],
    base_params: Mapping[str, Any],
    grid: Mapping[str, Sequence[Any]] | None,
    max_combinations: int,
) -> tuple[list[Strategy], list[dict[str, Any]]]:
    """Strategies for every grid combination (on top of the base parameters).

    Returns the valid strategies (duplicates removed, grid order kept) and the
    combinations the strategy's parameter schema rejected.
    """
    grid = {k: list(v) for k, v in (grid or {}).items()}
    for key, values in grid.items():
        if not values:
            raise ValueError(f"parameter grid for {key!r} is empty")
    keys = sorted(grid)
    # Count before building: a large grid must be refused without enumerating it.
    count = math.prod(len(grid[k]) for k in keys)
    if count > max_combinations:
        raise ValueError(
            f"{count} parameter combinations exceed the limit of {max_combinations} "
            "(backtest.walk_forward.max_param_combinations)"
        )
    combos = [
        dict(zip(keys, values, strict=True))
        for values in itertools.product(*(grid[k] for k in keys))
    ]
    valid: list[Strategy] = []
    invalid: list[dict[str, Any]] = []
    seen: set[str] = set()
    for combo in combos:
        try:
            strategy = strategy_cls({**base_params, **combo})
        except ValidationError as exc:
            invalid.append({"params": combo, "error": exc.errors()[0]["msg"]})
            continue
        if strategy.params_hash not in seen:
            seen.add(strategy.params_hash)
            valid.append(strategy)
    if not valid:
        raise ValueError("no valid parameter combination in the grid")
    return valid, invalid


@dataclass
class WindowResult:
    index: int
    train_start: date
    train_end: date
    test_start: date
    test_end: date
    selected: dict[str, Any]
    candidates: list[dict[str, Any]]
    train_metrics: dict[str, Any]
    test_metrics: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "train_start": self.train_start.isoformat(),
            "train_end": self.train_end.isoformat(),
            "test_start": self.test_start.isoformat(),
            "test_end": self.test_end.isoformat(),
            "selected": self.selected,
            "candidates": self.candidates,
            "train_metrics": self.train_metrics,
            "test_metrics": self.test_metrics,
        }


@dataclass
class WalkForwardResult:
    windows: list[WindowResult]
    oos_equity: list[EquityPoint]
    oos_trades: list[tuple[int, Trade]]
    oos_metrics: dict[str, Any]
    mean_is_sharpe: float | None
    sharpe_ratio_oos_to_is: float | None
    verdict: str
    reasons: list[str]
    trials: int
    invalid_params: list[dict[str, Any]]
    uncovered_sessions: int
    signal_stats: dict[str, Any] = field(default_factory=dict)
    order_stats: dict[str, int] = field(default_factory=dict)
    risk_events: list[dict[str, Any]] = field(default_factory=list)


def judge(
    oos: Mapping[str, Any], mean_is_sharpe: float | None, rules: WalkForwardRejection
) -> tuple[str, list[str]]:
    """Apply the rejection rules; returns ("rejected" | "not_rejected", reasons)."""
    reasons: list[str] = []
    trades = oos.get("trades") or 0
    if trades < rules.min_oos_trades:
        reasons.append(f"too few out-of-sample trades to judge: {trades} < {rules.min_oos_trades}")
    sharpe = oos.get("sharpe")
    if sharpe is None:
        reasons.append("out-of-sample Sharpe ratio undefined (no variation in returns)")
    elif sharpe < rules.min_oos_sharpe:
        reasons.append(
            f"out-of-sample Sharpe {sharpe:.2f} below the minimum {rules.min_oos_sharpe:.2f}"
        )
    if sharpe is not None and mean_is_sharpe is not None and mean_is_sharpe > 0:
        floor = mean_is_sharpe * (1 - rules.max_sharpe_degradation)
        if sharpe < floor:
            reasons.append(
                f"out-of-sample Sharpe {sharpe:.2f} degraded below {floor:.2f} "
                f"(mean in-sample {mean_is_sharpe:.2f}, allowed degradation "
                f"{rules.max_sharpe_degradation:.0%})"
            )
    max_dd = oos.get("max_drawdown") or 0.0
    if max_dd > rules.max_oos_drawdown_pct:
        reasons.append(
            f"out-of-sample max drawdown {max_dd:.1%} above the limit "
            f"{rules.max_oos_drawdown_pct:.1%}"
        )
    return ("rejected" if reasons else "not_rejected"), reasons


def _metric(m: Mapping[str, Any], name: str) -> float | None:
    value = m.get(name)
    return float(value) if value is not None else None


def run_walk_forward(
    bt: Backtester,
    strategies: Sequence[Strategy],
    symbols: Sequence[str],
    sessions: Sequence[date],
    config: WalkForwardConfig,
    *,
    risk_free_rate: float = 0.0,
    workers: int = 1,
    invalid_params: list[dict[str, Any]] | None = None,
) -> WalkForwardResult:
    windows = make_windows(sessions, config.train_sessions, config.test_sessions)
    if not windows:
        need = config.train_sessions + config.test_sessions
        raise ValueError(
            f"walk-forward needs at least {need} sessions "
            f"({config.train_sessions} train + {config.test_sessions} test), got {len(sessions)}"
        )
    last = windows[-1]
    covered = list(sessions[: last.index * config.test_sessions + len(last.train) + len(last.test)])
    streams = {s.params_hash: bt.signal_stream(s, symbols, covered, workers) for s in strategies}
    capital = bt.initial_capital
    results: list[WindowResult] = []
    oos_points: list[EquityPoint] = []
    oos_trades: list[tuple[int, Trade]] = []
    is_sharpes: list[float] = []
    signal_counts: Counter[str] = Counter()
    order_counts: Counter[str] = Counter()
    errors = 0
    risk_events: list[dict[str, Any]] = []
    base = capital
    for w in windows:
        candidates = []
        best: tuple[Strategy, dict[str, Any]] | None = None
        best_score: float | None = None
        for strategy in strategies:
            res = bt.run(strategy, symbols, w.train, stream=streams[strategy.params_hash])
            m = performance(capital, res.equity, res.trades, risk_free_rate)
            score = _metric(m, config.selection_metric)
            eligible = m["trades"] >= config.min_train_trades and score is not None
            candidates.append(
                {
                    "params_hash": strategy.params_hash,
                    "params": strategy.params.model_dump(mode="json"),
                    config.selection_metric: score,
                    "trades": m["trades"],
                    "eligible": eligible,
                }
            )
            if eligible and (best_score is None or score > best_score):
                best, best_score = (strategy, m), score
        if best is None:  # nothing eligible: fall back to the first combination
            first = strategies[0]
            res = bt.run(first, symbols, w.train, stream=streams[first.params_hash])
            best = (first, performance(capital, res.equity, res.trades, risk_free_rate))
        chosen, train_m = best
        if train_m.get("sharpe") is not None:
            is_sharpes.append(train_m["sharpe"])
        test = bt.run(chosen, symbols, w.test, stream=streams[chosen.params_hash])
        test_m = performance(capital, test.equity, test.trades, risk_free_rate)
        for p in test.equity:
            scale = base / capital
            oos_points.append(
                EquityPoint(
                    p.session,
                    p.equity * scale,
                    p.cash * scale,
                    p.gross_exposure * scale,
                    p.positions,
                )
            )
        base = oos_points[-1].equity
        oos_trades.extend((w.index, t) for t in test.trades)
        risk_events.extend({**e, "window": w.index} for e in test.risk_events)
        signal_counts.update(test.signal_stats["by_action"])
        errors += test.signal_stats["errors"]
        order_counts.update(test.order_stats)
        results.append(
            WindowResult(
                index=w.index,
                train_start=w.train[0],
                train_end=w.train[-1],
                test_start=w.test[0],
                test_end=w.test[-1],
                selected={
                    "params_hash": chosen.params_hash,
                    "params": chosen.params.model_dump(mode="json"),
                    "eligible": any(
                        c["eligible"] and c["params_hash"] == chosen.params_hash for c in candidates
                    ),
                },
                candidates=candidates,
                train_metrics=train_m,
                test_metrics=test_m,
            )
        )
    trades_only = [t for _, t in oos_trades]
    oos_metrics = {
        **return_metrics(capital, [p.equity for p in oos_points], risk_free_rate),
        **trade_metrics(trades_only),
    }
    mean_is = sum(is_sharpes) / len(is_sharpes) if is_sharpes else None
    ratio = None
    if mean_is is not None and mean_is > 0 and oos_metrics.get("sharpe") is not None:
        ratio = oos_metrics["sharpe"] / mean_is
    verdict, reasons = judge(oos_metrics, mean_is, config.rejection)
    last_test = windows[-1].test[-1]
    uncovered = sum(1 for d in sessions if d > last_test)
    return WalkForwardResult(
        windows=results,
        oos_equity=oos_points,
        oos_trades=oos_trades,
        oos_metrics=oos_metrics,
        mean_is_sharpe=mean_is,
        sharpe_ratio_oos_to_is=ratio,
        verdict=verdict,
        reasons=reasons,
        trials=len(strategies) * len(windows),
        invalid_params=list(invalid_params or []),
        uncovered_sessions=uncovered,
        signal_stats={"by_action": dict(signal_counts), "errors": errors},
        order_stats=dict(sorted(order_counts.items())),
        risk_events=risk_events,
    )
