"""Signal generation: load point-in-time bars, run strategies, store and audit.

The service proposes signals only. It places no orders and changes no risk
limits; Phase 4's risk engine evaluates every actionable signal independently.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

import pandas as pd

from backend.core.cache import Cache
from backend.core.calendar import TradingCalendar
from backend.core.clock import Clock
from backend.core.config import LoadedTradingConfig, normalize_symbol
from backend.core.enums import Adjustment, RunStatus, Timeframe
from backend.core.logging import get_logger
from backend.database.repositories.market import BarRepository, InstrumentRepository
from backend.database.repositories.signals import SignalRepository, StrategyRunRepository
from backend.database.repositories.system import AuditRepository
from backend.database.session import Database
from backend.strategies import indicators as ind
from backend.strategies.base import Signal, Strategy
from backend.strategies.context import MarketContext, SizingLimits

log = get_logger(__name__)

# Extra bars loaded beyond each strategy's minimum so recursive indicators (EMA,
# Wilder smoothing) have converged: (13/14)**250 < 1e-8, so values no longer
# depend on where the loaded window starts.
WARMUP_BARS = 250
LOCK_TTL_SECONDS = 15 * 60


@dataclass
class SignalRunResult:
    run_id: int
    status: RunStatus
    as_of: datetime
    signals: list[Signal] = field(default_factory=list)
    inserted: int = 0
    errors: list[dict[str, Any]] = field(default_factory=list)

    @property
    def actionable(self) -> int:
        return sum(1 for s in self.signals if s.is_actionable)

    def summary(self) -> dict[str, Any]:
        by_action: dict[str, int] = {}
        for s in self.signals:
            by_action[s.action.value] = by_action.get(s.action.value, 0) + 1
        return {
            "run_id": self.run_id,
            "status": self.status.value,
            "as_of": self.as_of.isoformat(),
            "signals": len(self.signals),
            "inserted": self.inserted,
            "by_action": by_action,
            "errors": self.errors,
        }


class SignalService:
    def __init__(
        self,
        db: Database,
        trading: LoadedTradingConfig,
        strategies: Sequence[Strategy],
        clock: Clock,
        calendar: TradingCalendar,
        cache: Cache,
    ):
        self.db = db
        self.trading = trading
        self.config = trading.config
        self.strategies = list(strategies)
        self.clock = clock
        self.calendar = calendar
        self.cache = cache

    @property
    def timeframe(self) -> Timeframe:
        return self.config.data.default_timeframe

    @property
    def adjustment(self) -> Adjustment:
        return self.config.data.bar_adjustment

    # -- inputs ------------------------------------------------------------------------

    def resolve_as_of(
        self, *, as_of: datetime | None = None, session_date: date | None = None
    ) -> datetime:
        """Decision time: explicit, the close of a completed session, or now."""
        now = self.clock.now()
        if as_of is not None and session_date is not None:
            raise ValueError("give either a session date or a decision time, not both")
        if as_of is not None:
            if as_of.tzinfo is None:
                raise ValueError("as_of needs a UTC offset")
            if as_of > now:
                raise ValueError("the decision time cannot be in the future")
            return as_of
        if session_date is not None:
            if not self.calendar.is_session(session_date):
                raise ValueError(f"{session_date} is not a trading session")
            close = self.calendar.session(session_date).close
            if close > now:
                raise ValueError(f"the {session_date} session has not closed yet")
            return close
        return now

    def select_strategies(self, names: Sequence[str] | None) -> list[Strategy]:
        if not self.strategies:
            raise ValueError("no strategies are enabled in the trading config")
        if not names:
            return list(self.strategies)
        enabled = {s.name: s for s in self.strategies}
        unknown = [n for n in names if n not in enabled]
        if unknown:
            raise ValueError(
                f"strategies not enabled: {', '.join(unknown)} "
                f"(enabled: {', '.join(sorted(enabled))})"
            )
        return [enabled[n] for n in dict.fromkeys(names)]

    def select_symbols(self, symbols: Sequence[str] | None) -> list[str]:
        if not symbols:
            return list(self.config.universe.symbols)
        return list(dict.fromkeys(normalize_symbol(s) for s in symbols))

    def load_frames(
        self, symbols: Sequence[str], as_of: datetime, bars_needed: int
    ) -> tuple[dict[str, pd.DataFrame], dict[str, int]]:
        """Bars available at ``as_of`` (most recent ``bars_needed``) and instrument ids."""
        frames: dict[str, pd.DataFrame] = {}
        ids: dict[str, int] = {}
        with self.db.session() as s:
            instruments = InstrumentRepository(s)
            bars = BarRepository(s)
            for symbol in symbols:
                inst = instruments.get(symbol)
                if inst is None:
                    continue
                ids[symbol] = inst.id
                frames[symbol] = bars.get_frame(
                    inst.id, self.timeframe, self.adjustment, as_of=as_of, limit=bars_needed
                )
        return frames, ids

    def build_context(
        self, as_of: datetime, symbols: Sequence[str], strategies: Sequence[Strategy]
    ) -> tuple[MarketContext, dict[str, int]]:
        bars_needed = max(s.required_bars for s in strategies) + WARMUP_BARS
        benchmark = self.config.universe.benchmark
        frames, ids = self.load_frames(
            list(dict.fromkeys([*symbols, benchmark])), as_of, bars_needed
        )
        risk = self.config.risk
        context = MarketContext(
            as_of=as_of,
            timeframe=self.timeframe,
            frames=frames,
            symbols=[s for s in symbols if s in ids],
            calendar=self.calendar,
            sizing=SizingLimits(risk.max_risk_per_trade_pct, risk.max_position_pct),
            quality=self.config.data.quality,
            benchmark=benchmark,
        )
        return context, ids

    # -- generation --------------------------------------------------------------------

    def generate(
        self,
        *,
        as_of: datetime | None = None,
        session_date: date | None = None,
        symbols: Sequence[str] | None = None,
        strategies: Sequence[str] | None = None,
        triggered_by: str = "system",
    ) -> SignalRunResult:
        decision_time = self.resolve_as_of(as_of=as_of, session_date=session_date)
        selected = self.select_strategies(strategies)
        universe = self.select_symbols(symbols)
        lock = f"signals:{self.timeframe.value}:{decision_time.isoformat()}"
        with self.cache.lock(lock, ttl_seconds=LOCK_TTL_SECONDS):
            return self._generate(decision_time, selected, universe, triggered_by)

    def _generate(
        self,
        as_of: datetime,
        strategies: list[Strategy],
        symbols: list[str],
        triggered_by: str,
    ) -> SignalRunResult:
        with self.db.session() as s:
            run = StrategyRunRepository(s).start(
                as_of=as_of,
                timeframe=self.timeframe.value,
                adjustment=self.adjustment.value,
                strategies=[st.describe() for st in strategies],
                symbols=symbols,
                benchmark=self.config.universe.benchmark,
                config_sha256=self.trading.sha256,
                triggered_by=triggered_by,
                now=self.clock.now(),
            )
            run_id = run.id
        result = SignalRunResult(run_id=run_id, status=RunStatus.RUNNING, as_of=as_of)
        try:
            context, ids = self.build_context(as_of, symbols, strategies)
            for symbol in symbols:
                if symbol not in ids:
                    result.errors.append(
                        {
                            "strategy": None,
                            "symbol": symbol,
                            "error": "unknown instrument: ingest its data first",
                        }
                    )
            for strategy in strategies:
                try:
                    out = strategy.run(context)
                except Exception as exc:
                    log.exception("strategy failed", extra={"strategy": strategy.name})
                    result.errors.append(
                        {
                            "strategy": strategy.name,
                            "symbol": None,
                            "error": f"{type(exc).__name__}: {exc}",
                        }
                    )
                    continue
                result.signals.extend(out.signals)
                result.errors.extend(
                    {"strategy": strategy.name, "symbol": sym, "error": err}
                    for sym, err in out.errors.items()
                )
            if not result.signals and result.errors:
                result.status = RunStatus.FAILED
            elif result.errors:
                result.status = RunStatus.PARTIAL
            else:
                result.status = RunStatus.SUCCEEDED
            with self.db.session() as s:
                now = self.clock.now()
                result.inserted = SignalRepository(s).insert(run_id, result.signals, ids, now)
                StrategyRunRepository(s).finish(
                    run_id,
                    status=result.status,
                    now=now,
                    signals_total=len(result.signals),
                    signals_inserted=result.inserted,
                    actionable=result.actionable,
                    errors=result.errors,
                )
                AuditRepository(s).record(
                    triggered_by,
                    "signals.generated",
                    now,
                    entity_type="strategy_run",
                    entity_id=run_id,
                    details={
                        **result.summary(),
                        "strategies": [f"{st.name}@{st.version}" for st in strategies],
                        "trading_config_sha256": self.trading.sha256,
                    },
                )
        except Exception as exc:
            result.status = RunStatus.FAILED
            message = f"{type(exc).__name__}: {exc}"
            with self.db.session() as s:
                StrategyRunRepository(s).finish(
                    run_id, status=RunStatus.FAILED, now=self.clock.now(), error=message
                )
                AuditRepository(s).record(
                    triggered_by,
                    "signals.failed",
                    self.clock.now(),
                    entity_type="strategy_run",
                    entity_id=run_id,
                    details={"error": message},
                )
            raise
        log.info("signals generated", extra=result.summary() | {"errors": len(result.errors)})
        return result

    # -- read side ---------------------------------------------------------------------

    def indicator_snapshot(self, symbol: str, as_of: datetime | None = None) -> dict[str, Any]:
        """Standard indicator values for a symbol from bars available at ``as_of``."""
        symbol = normalize_symbol(symbol)
        decision_time = self.resolve_as_of(as_of=as_of)
        benchmark = self.config.universe.benchmark
        frames, _ = self.load_frames(
            list(dict.fromkeys([symbol, benchmark])), decision_time, 252 + WARMUP_BARS
        )
        frame = frames.get(symbol)
        if frame is None or len(frame) == 0:
            raise LookupError(f"no bars stored for {symbol}")
        bench = frames.get(benchmark)
        bench_close = bench["close"] if bench is not None and len(bench) else None
        return {
            "symbol": symbol,
            "as_of": decision_time.isoformat(),
            "bar_ts": frame.index[-1].isoformat(),
            "bars_used": len(frame),
            "timeframe": self.timeframe.value,
            "adjustment": self.adjustment.value,
            "benchmark": benchmark if bench_close is not None else None,
            "values": ind.indicator_snapshot(frame, bench_close),
        }

    def strategy_catalog(self) -> list[dict[str, Any]]:
        """Every configured strategy, enabled or not, with its parameters."""
        from backend.strategies.registry import build_strategies

        enabled = {s.name for s in self.strategies}
        return [
            {**st.describe(), "enabled": st.name in enabled}
            for st in build_strategies(self.config.strategies, include_disabled=True)
        ]
