"""Signal streams: the live strategy code run at every decision time of a backtest.

A strategy's signals depend only on the data available at each decision time
(never on the simulated portfolio), so they are computed once per strategy and
parameter set and then replayed by the portfolio simulation. At each decision
time the strategy receives a ``MarketContext`` cut from the full history with
exactly the window live signal generation uses (``Strategy.lookback_bars``).

Dates can be spread over worker processes; each date is evaluated
independently, so the result does not depend on the number of workers.
"""

from __future__ import annotations

import multiprocessing
from collections.abc import Sequence
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from backend.core.enums import SignalAction
from backend.strategies.base import Signal, Strategy
from backend.strategies.context import PointInTimeHistory


@dataclass(frozen=True)
class Decision:
    """Everything one strategy proposed at one decision time."""

    as_of: datetime
    signals: dict[str, Signal] = field(default_factory=dict)  # symbol -> signal
    errors: dict[str, str] = field(default_factory=dict)  # symbol -> error


def evaluate(
    strategy: Strategy, history: PointInTimeHistory, symbols: Sequence[str], as_of: datetime
) -> Decision:
    context = history.context(as_of, symbols, limit=strategy.lookback_bars)
    out = strategy.run(context)
    return Decision(as_of, {s.symbol: s for s in out.signals}, dict(out.errors))


def _chunks(items: Sequence[Any], n: int) -> list[list[Any]]:
    size, extra = divmod(len(items), n)
    out, start = [], 0
    for i in range(n):
        end = start + size + (1 if i < extra else 0)
        if end > start:
            out.append(list(items[start:end]))
        start = end
    return out


# Worker-process state (set once per worker by the initializer).
_WORKER: dict[str, Any] = {}


def _init_worker(strategy_name: str, params: dict[str, Any], history, symbols) -> None:
    from backend.strategies.registry import STRATEGY_CLASSES

    _WORKER["strategy"] = STRATEGY_CLASSES[strategy_name](params)
    _WORKER["history"] = history
    _WORKER["symbols"] = symbols


def _run_chunk(times: list[datetime]) -> list[Decision]:
    return [evaluate(_WORKER["strategy"], _WORKER["history"], _WORKER["symbols"], t) for t in times]


def generate(
    strategy: Strategy,
    history: PointInTimeHistory,
    symbols: Sequence[str],
    decision_times: Sequence[datetime],
    *,
    workers: int = 1,
) -> dict[datetime, Decision]:
    """Signals of ``strategy`` at each decision time, keyed by decision time."""
    times = list(decision_times)
    if workers <= 1 or len(times) < 2 * workers:
        return {t: evaluate(strategy, history, symbols, t) for t in times}
    from backend.strategies.registry import STRATEGY_CLASSES

    if STRATEGY_CLASSES.get(strategy.name) is not type(strategy):
        raise ValueError("parallel signal generation needs a registered strategy")
    params = strategy.params.model_dump(mode="json")
    ctx = multiprocessing.get_context("spawn")  # safe inside threaded servers
    out: dict[datetime, Decision] = {}
    with ProcessPoolExecutor(
        max_workers=workers,
        mp_context=ctx,
        initializer=_init_worker,
        initargs=(strategy.name, params, history, list(symbols)),
    ) as pool:
        for decisions in pool.map(_run_chunk, _chunks(times, workers)):
            for d in decisions:
                out[d.as_of] = d
    return {t: out[t] for t in times}


def stream_stats(stream: dict[datetime, Decision]) -> dict[str, Any]:
    counts = {a.value: 0 for a in SignalAction}
    errors = 0
    first_error: str | None = None
    for decision in stream.values():
        for sig in decision.signals.values():
            counts[sig.action.value] += 1
        errors += len(decision.errors)
        if decision.errors and first_error is None:
            symbol, message = next(iter(decision.errors.items()))
            first_error = f"{decision.as_of.isoformat()} {symbol}: {message}"
    return {
        "decisions": len(stream),
        "by_action": counts,
        "errors": errors,
        "first_error": first_error,
    }
