"""Backtest jobs: validate the request, load stored bars, simulate, persist, audit.

Results are computed only from bars stored in the database (``price_bars``);
there is no other input path. Every stored result carries its data range and
provenance (providers, bar counts, a fingerprint of the exact bars used, and a
synthetic-data flag), the cost model and the plain-language assumptions, so no
figure is ever reported without them.

Backtests never change the trading config: parameter overrides and grids are
research inputs, stored with the result, and nothing is enabled automatically.
"""

from __future__ import annotations

import time
import uuid
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import date
from typing import Any

import pandas as pd
from pydantic import ValidationError

from backend.backtesting.benchmarks import buy_and_hold
from backend.backtesting.costs import CostModel
from backend.backtesting.engine import Backtester, BacktestResult, HaltPolicy
from backend.backtesting.metrics import performance, relative_metrics
from backend.backtesting.report import assumptions, data_fingerprint, is_synthetic, json_safe
from backend.backtesting.walkforward import parameter_sets, run_walk_forward
from backend.core.calendar import TradingCalendar
from backend.core.clock import Clock
from backend.core.config import (
    LoadedTradingConfig,
    WalkForwardConfig,
    format_validation_errors,
    normalize_symbol,
)
from backend.core.enums import Timeframe
from backend.core.logging import get_logger
from backend.database.repositories.backtests import BacktestRepository
from backend.database.repositories.market import BarRepository, InstrumentRepository
from backend.database.repositories.system import AuditRepository
from backend.database.session import Database
from backend.risk.engine import RiskEngine
from backend.strategies.base import Strategy
from backend.strategies.context import PointInTimeHistory, SizingLimits
from backend.strategies.registry import STRATEGY_CLASSES

log = get_logger(__name__)

MAX_SYMBOLS = 500


@dataclass
class BacktestPlan:
    """A validated request, ready to run as a job."""

    kind: str  # single | walk_forward | compare
    strategies: list[Strategy]
    sessions: list[date]
    symbols: list[str]
    initial_capital: float
    param_grid: dict[str, list[Any]] | None = None
    invalid_params: list[dict[str, Any]] = field(default_factory=list)
    walk_forward: WalkForwardConfig | None = None

    def describe(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "strategies": [f"{s.name}@{s.version}:{s.params_hash[:12]}" for s in self.strategies],
            "start": self.sessions[0].isoformat(),
            "end": self.sessions[-1].isoformat(),
            "symbols": len(self.symbols),
            "initial_capital": self.initial_capital,
            "param_grid": self.param_grid,
        }


@dataclass
class BacktestRunResult:
    run_id: int | None
    kind: str
    backtests: list[dict[str, Any]]
    group_id: str | None = None

    def summary(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "run_id": self.run_id,
            "group_id": self.group_id,
            "backtests": self.backtests,
        }


class BacktestService:
    def __init__(
        self, db: Database, trading: LoadedTradingConfig, clock: Clock, calendar: TradingCalendar
    ):
        self.db = db
        self.trading = trading
        self.config = trading.config
        self.settings = trading.config.backtest
        self.clock = clock
        self.calendar = calendar
        self.costs = CostModel(self.settings.costs)
        self.risk = RiskEngine(self.config.risk, trading.sha256)
        self.halts = HaltPolicy.from_config(self.settings)

    @property
    def timeframe(self) -> Timeframe:
        return self.config.data.default_timeframe

    # -- validation ------------------------------------------------------------------

    def resolve_sessions(self, start: date, end: date) -> list[date]:
        if self.timeframe is not Timeframe.DAY_1:
            raise ValueError("backtests support daily bars only (data.default_timeframe: 1Day)")
        if end < start:
            raise ValueError("end must not be before start")
        last_closed = self.calendar.last_completed_session(self.clock.now())
        if end > last_closed:
            raise ValueError(f"end {end} is after the last completed session {last_closed}")
        sessions = self.calendar.sessions(start, end)
        if len(sessions) < 2:
            raise ValueError("the range must contain at least two trading sessions")
        return sessions

    def build_strategy(self, name: str, overrides: Mapping[str, Any] | None = None) -> Strategy:
        cls = STRATEGY_CLASSES.get(name)
        if cls is None:
            raise ValueError(
                f"unknown strategy {name!r} (known: {', '.join(sorted(STRATEGY_CLASSES))})"
            )
        entry = self.config.strategies.get(name)
        params = {**(entry.params if entry else {}), **dict(overrides or {})}
        try:
            return cls(params)
        except ValidationError as exc:
            raise ValueError(
                f"invalid parameters for {name}:\n{format_validation_errors(exc)}"
            ) from None

    def resolve_symbols(self, symbols: Sequence[str] | None) -> list[str]:
        if not symbols:
            return list(self.config.universe.symbols)
        out = list(dict.fromkeys(normalize_symbol(s) for s in symbols))
        if len(out) > MAX_SYMBOLS:
            raise ValueError(f"at most {MAX_SYMBOLS} symbols per backtest")
        return out

    def _capital(self, initial_capital: float | None) -> float:
        capital = self.settings.initial_capital if initial_capital is None else initial_capital
        if not 0 < capital <= 1e10:
            raise ValueError("initial capital must be positive")
        return float(capital)

    def plan_backtest(
        self,
        *,
        strategy: str,
        start: date,
        end: date,
        symbols: Sequence[str] | None = None,
        params: Mapping[str, Any] | None = None,
        initial_capital: float | None = None,
    ) -> BacktestPlan:
        return BacktestPlan(
            kind="single",
            strategies=[self.build_strategy(strategy, params)],
            sessions=self.resolve_sessions(start, end),
            symbols=self.resolve_symbols(symbols),
            initial_capital=self._capital(initial_capital),
        )

    def plan_compare(
        self,
        *,
        start: date,
        end: date,
        strategies: Sequence[str] | None = None,
        symbols: Sequence[str] | None = None,
        initial_capital: float | None = None,
    ) -> BacktestPlan:
        names = list(dict.fromkeys(strategies or [])) or [
            name for name, entry in self.config.strategies.items() if entry.enabled
        ]
        if not names:
            raise ValueError("no strategies to compare: none given and none enabled")
        return BacktestPlan(
            kind="compare",
            strategies=[self.build_strategy(n) for n in names],
            sessions=self.resolve_sessions(start, end),
            symbols=self.resolve_symbols(symbols),
            initial_capital=self._capital(initial_capital),
        )

    def plan_walk_forward(
        self,
        *,
        strategy: str,
        start: date,
        end: date,
        symbols: Sequence[str] | None = None,
        params: Mapping[str, Any] | None = None,
        param_grid: Mapping[str, Sequence[Any]] | None = None,
        train_sessions: int | None = None,
        test_sessions: int | None = None,
        initial_capital: float | None = None,
    ) -> BacktestPlan:
        base = self.build_strategy(strategy, params)
        wf = self.settings.walk_forward
        updates = {
            k: v
            for k, v in {"train_sessions": train_sessions, "test_sessions": test_sessions}.items()
            if v is not None
        }
        try:
            wf = WalkForwardConfig.model_validate({**wf.model_dump(), **updates})
        except ValidationError as exc:
            raise ValueError(
                f"invalid walk-forward settings:\n{format_validation_errors(exc)}"
            ) from None
        sessions = self.resolve_sessions(start, end)
        if len(sessions) < wf.train_sessions + wf.test_sessions:
            raise ValueError(
                f"walk-forward needs at least {wf.train_sessions + wf.test_sessions} sessions "
                f"({wf.train_sessions} train + {wf.test_sessions} test); "
                f"the range has {len(sessions)}"
            )
        grid = {k: list(v) for k, v in (param_grid or {}).items()}
        strategies, invalid = parameter_sets(
            type(base), base.params.model_dump(), grid, wf.max_param_combinations
        )
        return BacktestPlan(
            kind="walk_forward",
            strategies=strategies,
            sessions=sessions,
            symbols=self.resolve_symbols(symbols),
            initial_capital=self._capital(initial_capital),
            param_grid=grid or None,
            invalid_params=invalid,
            walk_forward=wf,
        )

    # -- data ------------------------------------------------------------------------

    def load_history(
        self, symbols: Sequence[str], sessions: Sequence[date], lookback: int
    ) -> tuple[PointInTimeHistory, list[str], dict[str, Any]]:
        """Stored bars from the warm-up start to the last session's close."""
        benchmark = self.config.universe.benchmark
        warm = sessions[0]
        for _ in range(lookback + self.config.risk.liquidity_lookback_days):
            warm = self.calendar.previous_session(warm)
        start_ts = self.calendar.daily_bar_timestamp(warm)
        as_of = self.calendar.session(sessions[-1]).close
        tf, adj = self.timeframe, self.config.data.bar_adjustment
        frames: dict[str, pd.DataFrame] = {}
        providers: Counter[str] = Counter()
        coverage: dict[str, dict[str, Any]] = {}
        with self.db.session() as s:
            instruments, bars = InstrumentRepository(s), BarRepository(s)
            for symbol in dict.fromkeys([*symbols, benchmark]):
                inst = instruments.get(symbol)
                if inst is None:
                    continue
                frame = bars.get_frame(inst.id, tf, adj, start=start_ts, as_of=as_of)
                if len(frame) == 0:
                    continue
                frames[symbol] = frame
                providers.update(
                    bars.provider_counts(inst.id, tf, adj, start=start_ts, as_of=as_of)
                )
                coverage[symbol] = {
                    "first_bar": frame.index[0].isoformat(),
                    "last_bar": frame.index[-1].isoformat(),
                    "bars": len(frame),
                }
        tradable = [s for s in symbols if s in frames]
        if not tradable:
            raise ValueError(
                "no stored bars for any requested symbol in this range; ingest data first"
            )
        history = PointInTimeHistory(
            frames,
            timeframe=tf,
            calendar=self.calendar,
            sizing=SizingLimits(
                self.config.risk.max_risk_per_trade_pct, self.config.risk.max_position_pct
            ),
            quality=self.config.data.quality,
            benchmark=benchmark,
        )
        first_decision = self.calendar.session(sessions[0]).close
        info = {
            "timeframe": tf.value,
            "adjustment": adj.value,
            "first_session": sessions[0].isoformat(),
            "last_session": sessions[-1].isoformat(),
            "sessions": len(sessions),
            "warmup_from": warm.isoformat(),
            "bars": int(sum(len(f) for f in frames.values())),
            "symbols_requested": len(symbols),
            "symbols_with_data": tradable,
            "symbols_without_data": [s for s in symbols if s not in frames],
            "benchmark": benchmark if benchmark in frames else None,
            "providers": dict(sorted(providers.items())),
            "synthetic_data": is_synthetic(providers),
            "fingerprint_sha256": data_fingerprint(frames),
            "coverage": coverage,
            "bars_before_start": {s: history.available_rows(s, first_decision) for s in tradable},
        }
        return history, tradable, info

    def _data_warnings(self, info: Mapping[str, Any], lookback: int, required: int) -> list[str]:
        out = []
        if info["symbols_without_data"]:
            out.append(
                f"{len(info['symbols_without_data'])} requested symbols have no stored bars and "
                f"were left out: {', '.join(info['symbols_without_data'][:20])}"
            )
        if info["benchmark"] is None:
            out.append("no stored bars for the benchmark; benchmark comparison unavailable")
        short = [s for s, n in info["bars_before_start"].items() if n < required]
        if short:
            out.append(
                f"{len(short)} symbols had fewer than the {required} bars the strategy needs "
                "at the start, so early decisions were HOLD (insufficient history)"
            )
        thin = [s for s, n in info["bars_before_start"].items() if required <= n < lookback]
        if thin:
            out.append(
                f"{len(thin)} symbols had less than the full {lookback}-bar window at the start; "
                "recursive indicators may not have fully converged for early decisions"
            )
        return out

    def _backtester(self, history: PointInTimeHistory, capital: float) -> Backtester:
        return Backtester(
            history=history,
            calendar=self.calendar,
            costs=self.costs,
            risk=self.risk,
            initial_capital=capital,
            halts=self.halts,
        )

    def _benchmarks(
        self, bt: Backtester, tradable: list[str], sessions: list[date], equity
    ) -> tuple[dict[str, Any], dict[str, Any] | None]:
        rf = self.settings.risk_free_rate
        out: dict[str, Any] = {}
        relative = None
        benchmark = self.config.universe.benchmark
        for name, symbols in ((benchmark, [benchmark]), ("equal_weight_universe", tradable)):
            res = buy_and_hold(bt, name, symbols, sessions)
            if res is None:
                out[name] = {"available": False, "reason": "no bar on the first session"}
                continue
            out[name] = {
                "available": True,
                "symbols": len(res.symbols),
                "excluded": res.excluded,
                **performance(res.initial_capital, res.equity, [], rf),
            }
            if name == benchmark:
                relative = relative_metrics(
                    bt.initial_capital, equity, res.initial_capital, res.equity
                )
        return out, relative

    def _assumptions(self, capital: float, synthetic: bool) -> list[str]:
        return assumptions(
            costs=self.costs,
            risk=self.config.risk,
            halts=self.halts,
            adjustment=self.config.data.bar_adjustment,
            initial_capital=capital,
            risk_free_rate=self.settings.risk_free_rate,
            allow_short=self.config.risk.allow_short,
            synthetic=synthetic,
        )

    def _settings(self, plan: BacktestPlan) -> dict[str, Any]:
        return {
            "risk": self.config.risk.model_dump(),
            "halt_policy": asdict(self.halts),
            "risk_free_rate": self.settings.risk_free_rate,
            "signal_workers": self.settings.signal_workers,
            "walk_forward": plan.walk_forward.model_dump() if plan.walk_forward else None,
        }

    # -- execution -------------------------------------------------------------------

    def execute(self, plan: BacktestPlan, triggered_by: str) -> BacktestRunResult:
        if plan.kind == "single":
            summary = self._run_single(plan, plan.strategies[0], triggered_by, None)
            return BacktestRunResult(summary["id"], "single", [summary])
        if plan.kind == "walk_forward":
            summary = self._run_walk_forward(plan, triggered_by)
            return BacktestRunResult(summary["id"], "walk_forward", [summary])
        if plan.kind == "compare":
            group = uuid.uuid4().hex
            summaries = []
            for strategy in plan.strategies:
                try:
                    summaries.append(self._run_single(plan, strategy, triggered_by, group))
                except Exception as exc:  # recorded as a failed backtest; continue with the rest
                    summaries.append(
                        {
                            "strategy": strategy.name,
                            "status": "failed",
                            "error": f"{type(exc).__name__}: {exc}",
                        }
                    )
            return BacktestRunResult(None, "compare", summaries, group_id=group)
        raise ValueError(f"unknown plan kind {plan.kind!r}")

    def _start(
        self,
        plan: BacktestPlan,
        strategy: Strategy,
        kind: str,
        triggered_by: str,
        group: str | None,
    ) -> int:
        with self.db.session() as s:
            row = BacktestRepository(s).start(
                group_id=group,
                kind=kind,
                strategy=strategy.name,
                strategy_version=strategy.version,
                params=strategy.params.model_dump(mode="json"),
                params_hash=strategy.params_hash,
                param_grid=plan.param_grid,
                symbols=plan.symbols,
                benchmark=self.config.universe.benchmark,
                timeframe=self.timeframe.value,
                adjustment=self.config.data.bar_adjustment.value,
                start_date=plan.sessions[0],
                end_date=plan.sessions[-1],
                initial_capital=plan.initial_capital,
                costs=json_safe(self.costs.describe()),
                settings=json_safe(self._settings(plan)),
                assumptions=[],
                data={},
                verdict_reasons=[],
                signal_stats={},
                order_stats={},
                warnings=[],
                config_sha256=self.trading.sha256,
                triggered_by=triggered_by,
                started_at=self.clock.now(),
            )
            return row.id

    def _fail(self, backtest_id: int, exc: Exception, triggered_by: str) -> None:
        message = f"{type(exc).__name__}: {exc}"
        with self.db.session() as s:
            BacktestRepository(s).fail(backtest_id, now=self.clock.now(), error=message)
            AuditRepository(s).record(
                triggered_by,
                "backtest.failed",
                self.clock.now(),
                entity_type="backtest",
                entity_id=backtest_id,
                details={"error": message},
            )

    def _finish(
        self,
        backtest_id: int,
        triggered_by: str,
        trades: list,
        audit: dict[str, Any],
        **fields: Any,
    ) -> None:
        with self.db.session() as s:
            repo = BacktestRepository(s)
            repo.finish(
                backtest_id, now=self.clock.now(), **{k: json_safe(v) for k, v in fields.items()}
            )
            repo.add_trades(backtest_id, trades)
            AuditRepository(s).record(
                triggered_by,
                "backtest.completed",
                self.clock.now(),
                entity_type="backtest",
                entity_id=backtest_id,
                details=json_safe(audit),
            )

    def _run_single(
        self, plan: BacktestPlan, strategy: Strategy, triggered_by: str, group: str | None
    ) -> dict[str, Any]:
        backtest_id = self._start(plan, strategy, "single", triggered_by, group)
        started = time.perf_counter()
        try:
            history, tradable, info = self.load_history(
                plan.symbols, plan.sessions, strategy.lookback_bars
            )
            bt = self._backtester(history, plan.initial_capital)
            result: BacktestResult = bt.run(
                strategy, tradable, plan.sessions, workers=self.settings.signal_workers
            )
            metrics = performance(
                plan.initial_capital, result.equity, result.trades, self.settings.risk_free_rate
            )
            benchmarks, relative = self._benchmarks(bt, tradable, plan.sessions, result.equity)
            metrics["vs_benchmark"] = relative
            warnings = self._data_warnings(info, strategy.lookback_bars, strategy.required_bars)
            warnings += result.warnings
            info["duration_seconds"] = round(time.perf_counter() - started, 3)
            summary = self._summary(backtest_id, "single", strategy, plan, metrics, info, None)
            self._finish(
                backtest_id,
                triggered_by,
                [(None, t) for t in result.trades],
                summary,
                data=info,
                assumptions=self._assumptions(plan.initial_capital, info["synthetic_data"]),
                metrics=metrics,
                benchmarks=benchmarks,
                equity_curve=[p.to_list() for p in result.equity],
                signal_stats=result.signal_stats,
                order_stats=result.order_stats,
                warnings=warnings,
                risk_events=result.risk_events,
            )
        except Exception as exc:
            log.exception("backtest failed", extra={"backtest_id": backtest_id})
            self._fail(backtest_id, exc, triggered_by)
            raise
        return summary

    def _run_walk_forward(self, plan: BacktestPlan, triggered_by: str) -> dict[str, Any]:
        base = plan.strategies[0]
        backtest_id = self._start(plan, base, "walk_forward", triggered_by, None)
        started = time.perf_counter()
        try:
            lookback = max(s.lookback_bars for s in plan.strategies)
            required = max(s.required_bars for s in plan.strategies)
            history, tradable, info = self.load_history(plan.symbols, plan.sessions, lookback)
            bt = self._backtester(history, plan.initial_capital)
            wf = run_walk_forward(
                bt,
                plan.strategies,
                tradable,
                plan.sessions,
                plan.walk_forward,
                risk_free_rate=self.settings.risk_free_rate,
                workers=self.settings.signal_workers,
                invalid_params=plan.invalid_params,
            )
            oos_sessions = [p.session for p in wf.oos_equity]
            benchmarks, relative = self._benchmarks(bt, tradable, oos_sessions, wf.oos_equity)
            metrics = {
                **wf.oos_metrics,
                "sample": "out_of_sample",
                "mean_in_sample_sharpe": wf.mean_is_sharpe,
                "sharpe_ratio_oos_to_is": wf.sharpe_ratio_oos_to_is,
                "vs_benchmark": relative,
            }
            warnings = self._data_warnings(info, lookback, required)
            if wf.uncovered_sessions:
                warnings.append(
                    f"the last {wf.uncovered_sessions} sessions do not fill a whole test window "
                    "and were not evaluated"
                )
            if plan.invalid_params:
                warnings.append(
                    f"{len(plan.invalid_params)} grid combinations were invalid and skipped"
                )
            info["out_of_sample_start"] = oos_sessions[0].isoformat()
            info["out_of_sample_end"] = oos_sessions[-1].isoformat()
            info["duration_seconds"] = round(time.perf_counter() - started, 3)
            summary = self._summary(
                backtest_id, "walk_forward", base, plan, metrics, info, wf.verdict
            )
            summary["verdict_reasons"] = wf.reasons
            summary["trials"] = wf.trials
            self._finish(
                backtest_id,
                triggered_by,
                list(wf.oos_trades),
                summary,
                data=info,
                assumptions=self._assumptions(plan.initial_capital, info["synthetic_data"]),
                metrics=metrics,
                benchmarks=benchmarks,
                windows=[w.to_dict() for w in wf.windows],
                verdict=wf.verdict,
                verdict_reasons=wf.reasons,
                trials=wf.trials,
                equity_curve=[p.to_list() for p in wf.oos_equity],
                signal_stats=wf.signal_stats,
                order_stats=wf.order_stats,
                warnings=warnings,
                risk_events=wf.risk_events,
            )
        except Exception as exc:
            log.exception("walk-forward failed", extra={"backtest_id": backtest_id})
            self._fail(backtest_id, exc, triggered_by)
            raise
        return summary

    def _summary(
        self,
        backtest_id: int,
        kind: str,
        strategy: Strategy,
        plan: BacktestPlan,
        metrics: Mapping[str, Any],
        info: Mapping[str, Any],
        verdict: str | None,
    ) -> dict[str, Any]:
        return json_safe(
            {
                "id": backtest_id,
                "kind": kind,
                "status": "succeeded",
                "strategy": strategy.name,
                "params_hash": strategy.params_hash,
                "start": plan.sessions[0].isoformat(),
                "end": plan.sessions[-1].isoformat(),
                "synthetic_data": info["synthetic_data"],
                "total_return": metrics.get("total_return"),
                "sharpe": metrics.get("sharpe"),
                "max_drawdown": metrics.get("max_drawdown"),
                "trades": metrics.get("trades"),
                "verdict": verdict,
            }
        )
