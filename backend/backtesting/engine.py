"""Event-driven daily backtest: the live strategy code replayed session by session.

Sequence for every session ``d`` of the backtest window:

1. **Open.** Orders decided at the previous close execute at ``d``'s open:
   exits first, then entries in priority order (higher confidence first, then
   symbol). Market orders pay half-spread, slippage and impact (``CostModel``).
   An entry is cancelled if the open is already at or beyond its stop or
   target, or if the symbol has no bar that day.
2. **Session.** Each open position's stop and target are checked against the
   bar. A position held overnight whose open gaps through its stop exits at the
   open; one that opens at or above its target exits at the target (no price
   improvement is credited). Otherwise the stop fills at the stop price (plus
   costs) when the low reaches it, and the target fills at the target when the
   high trades through it by the half-spread. If both are reached in the same
   bar, the stop is assumed to come first.
3. **Close.** Positions are marked at the close and an equity point recorded.
4. **Decision.** The strategy's signals for the decision time ``d``'s close
   (computed only from bars available then) become orders for the next open.

Decisions never fill at the bar that produced them. Positions are long only;
SELL signals close a held position. Position sizes follow interim rules taken
from the risk config (``PortfolioRules``) until the Phase 4 risk engine exists.
"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from typing import Any

import numpy as np
import pandas as pd

from backend.backtesting.costs import CostModel, Fill
from backend.backtesting.signals import Decision, generate, stream_stats
from backend.core.calendar import TradingCalendar
from backend.core.config import BacktestConfig, RiskConfig
from backend.core.enums import SignalAction
from backend.core.sizing import risk_based_quantity
from backend.strategies.base import Strategy
from backend.strategies.context import PointInTimeHistory


@dataclass(frozen=True)
class PortfolioRules:
    """Interim position rules used by backtests until the Phase 4 risk engine.

    Values come from the ``risk`` and ``backtest`` config sections. Daily-loss
    and drawdown halts, correlation limits and order-count limits are not
    simulated yet.
    """

    risk_per_trade_pct: float
    max_position_pct: float
    max_gross_exposure_pct: float
    max_open_positions: int
    min_avg_dollar_volume: float
    max_participation_of_adv: float
    adv_window: int

    @classmethod
    def from_config(cls, risk: RiskConfig, backtest: BacktestConfig) -> PortfolioRules:
        return cls(
            risk_per_trade_pct=risk.max_risk_per_trade_pct,
            max_position_pct=risk.max_position_pct,
            max_gross_exposure_pct=risk.max_gross_exposure_pct,
            max_open_positions=risk.max_open_positions,
            min_avg_dollar_volume=risk.min_avg_dollar_volume,
            max_participation_of_adv=backtest.max_participation_of_adv,
            adv_window=backtest.adv_window,
        )


@dataclass
class Position:
    symbol: str
    qty: int
    entry_price: float
    entry_commission: float
    entry_cost: float
    entry_session: date
    entry_decision_at: datetime
    stop: float
    target: float
    confidence: float
    reason: str
    last_close: float
    adv: float
    bars_held: int = 0


@dataclass(frozen=True)
class Trade:
    symbol: str
    qty: int
    entry_decision_at: datetime
    entry_session: date
    entry_price: float
    stop: float
    target: float
    exit_session: date
    exit_price: float
    exit_reason: str
    gross_pnl: float
    commission: float
    slippage_cost: float
    net_pnl: float
    return_pct: float
    bars_held: int
    confidence: float
    entry_reason: str

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        for key in ("entry_decision_at",):
            d[key] = d[key].isoformat()
        for key in ("entry_session", "exit_session"):
            d[key] = d[key].isoformat()
        return d


@dataclass(frozen=True)
class EquityPoint:
    session: date
    equity: float
    cash: float
    gross_exposure: float
    positions: int

    def to_list(self) -> list[Any]:
        return [
            self.session.isoformat(),
            self.equity,
            self.cash,
            self.gross_exposure,
            self.positions,
        ]


@dataclass
class _Order:
    symbol: str
    is_entry: bool
    decision_at: datetime
    qty: int = 0
    stop: float = 0.0
    target: float = 0.0
    confidence: float = 0.0
    reason: str = ""
    adv: float = 0.0


@dataclass
class BacktestResult:
    strategy: dict[str, Any]
    symbols: list[str]
    sessions: list[date]
    initial_capital: float
    equity: list[EquityPoint]
    trades: list[Trade]
    signal_stats: dict[str, Any]
    order_stats: dict[str, int]
    warnings: list[str] = field(default_factory=list)

    @property
    def final_equity(self) -> float:
        return self.equity[-1].equity if self.equity else self.initial_capital


@dataclass(frozen=True)
class _Bar:
    open: float
    high: float
    low: float
    close: float


class _Market:
    """Per-symbol bars keyed by session date, plus causal average volumes."""

    def __init__(self, history: PointInTimeHistory, calendar: TradingCalendar, adv_window: int):
        self.bars: dict[str, dict[date, _Bar]] = {}
        self.adv: dict[str, dict[date, float]] = {}
        self.adv_dollar: dict[str, dict[date, float]] = {}
        self.last_date: dict[str, date | None] = {}
        for symbol, frame in history.frames.items():
            if len(frame) == 0:
                self.bars[symbol], self.adv[symbol], self.adv_dollar[symbol] = {}, {}, {}
                self.last_date[symbol] = None
                continue
            dates = [calendar.local_date(ts.to_pydatetime()) for ts in frame.index]
            o, h, lo, c, v = (
                frame[k].to_numpy(dtype=float) for k in ("open", "high", "low", "close", "volume")
            )
            self.bars[symbol] = {d: _Bar(o[i], h[i], lo[i], c[i]) for i, d in enumerate(dates)}
            # Average over the adv_window bars up to and including each session:
            # known at that session's close, i.e. at the decision time.
            vol = pd.Series(v)
            adv = vol.rolling(adv_window, min_periods=adv_window).mean().to_numpy()
            adv_d = (
                (pd.Series(c) * vol).rolling(adv_window, min_periods=adv_window).mean().to_numpy()
            )
            self.adv[symbol] = dict(zip(dates, adv, strict=True))
            self.adv_dollar[symbol] = dict(zip(dates, adv_d, strict=True))
            self.last_date[symbol] = dates[-1]

    def bar(self, symbol: str, d: date) -> _Bar | None:
        return self.bars.get(symbol, {}).get(d)


def _finite_positive(x: float | None) -> bool:
    return x is not None and math.isfinite(x) and x > 0


class Backtester:
    def __init__(
        self,
        *,
        history: PointInTimeHistory,
        calendar: TradingCalendar,
        costs: CostModel,
        rules: PortfolioRules,
        initial_capital: float,
    ):
        if not initial_capital > 0:
            raise ValueError("initial capital must be positive")
        self.history = history
        self.calendar = calendar
        self.costs = costs
        self.rules = rules
        self.initial_capital = float(initial_capital)
        self.market = _Market(history, calendar, rules.adv_window)

    def decision_time(self, d: date) -> datetime:
        return self.calendar.session(d).close

    def decision_times(self, sessions: Sequence[date]) -> list[datetime]:
        """Decision times whose orders can fill inside ``sessions`` (all but the last close)."""
        return [self.decision_time(d) for d in sessions[:-1]]

    def signal_stream(
        self, strategy: Strategy, symbols: Sequence[str], sessions: Sequence[date], workers: int = 1
    ) -> dict[datetime, Decision]:
        return generate(
            strategy, self.history, symbols, self.decision_times(sessions), workers=workers
        )

    # -- simulation ------------------------------------------------------------------

    def run(
        self,
        strategy: Strategy,
        symbols: Sequence[str],
        sessions: Sequence[date],
        stream: Mapping[datetime, Decision] | None = None,
        workers: int = 1,
    ) -> BacktestResult:
        sessions = list(sessions)
        if len(sessions) < 2:
            raise ValueError("a backtest needs at least two sessions")
        if any(not self.calendar.is_session(d) for d in sessions):
            raise ValueError("backtest dates must be trading sessions")
        if sessions != sorted(set(sessions)):
            raise ValueError("backtest sessions must be increasing and unique")
        symbols = list(symbols)
        if stream is None:
            stream = self.signal_stream(strategy, symbols, sessions, workers)
        sim = _Simulation(self, symbols)
        for i, d in enumerate(sessions):
            sim.open(d)
            sim.session(d)
            sim.close(d)
            if i < len(sessions) - 1:
                decision = stream.get(self.decision_time(d))
                if decision is None:
                    raise ValueError(f"no signals for decision time {self.decision_time(d)}")
                sim.decide(d, decision)
        sim.liquidate(sessions[-1])
        used = {self.decision_time(d) for d in sessions[:-1]}
        stats = stream_stats({t: dec for t, dec in stream.items() if t in used})
        return BacktestResult(
            strategy=strategy.describe(),
            symbols=symbols,
            sessions=sessions,
            initial_capital=self.initial_capital,
            equity=sim.equity,
            trades=sim.trades,
            signal_stats=stats,
            order_stats=dict(sorted(sim.stats.items())),
            warnings=sim.warnings(),
        )


class _Simulation:
    def __init__(self, bt: Backtester, symbols: list[str]):
        self.bt = bt
        self.costs = bt.costs
        self.rules = bt.rules
        self.market = bt.market
        self.symbols = symbols
        self.cash = bt.initial_capital
        self.positions: dict[str, Position] = {}
        self.pending: list[_Order] = []
        self.trades: list[Trade] = []
        self.equity: list[EquityPoint] = []
        self.stats: Counter[str] = Counter()
        self.entered_today: set[str] = set()

    # -- helpers ---------------------------------------------------------------------

    def _close_position(self, pos: Position, fill: Fill, d: date, reason: str) -> None:
        self.cash += pos.qty * fill.price - fill.commission
        gross = (fill.price - pos.entry_price) * pos.qty
        commission = pos.entry_commission + fill.commission
        net = gross - commission
        invested = pos.entry_price * pos.qty + pos.entry_commission
        self.trades.append(
            Trade(
                symbol=pos.symbol,
                qty=pos.qty,
                entry_decision_at=pos.entry_decision_at,
                entry_session=pos.entry_session,
                entry_price=pos.entry_price,
                stop=pos.stop,
                target=pos.target,
                exit_session=d,
                exit_price=fill.price,
                exit_reason=reason,
                gross_pnl=gross,
                commission=commission,
                slippage_cost=pos.entry_cost + fill.cost_vs_reference,
                net_pnl=net,
                return_pct=net / invested,
                bars_held=pos.bars_held,
                confidence=pos.confidence,
                entry_reason=pos.reason,
            )
        )
        del self.positions[pos.symbol]
        self.stats[f"exit_{reason}"] += 1

    def _market_sell(self, pos: Position, reference: float) -> Fill:
        return self.costs.market_sell(reference, pos.qty, pos.adv)

    # -- phases ----------------------------------------------------------------------

    def open(self, d: date) -> None:
        self.entered_today = set()
        # Positions whose data has ended (e.g. delisted) are closed at their last close.
        for pos in list(self.positions.values()):
            last = self.market.last_date.get(pos.symbol)
            if last is not None and last < d:
                self._close_position(pos, self._market_sell(pos, pos.last_close), d, "data_ended")
        orders, self.pending = self.pending, []
        for order in [o for o in orders if not o.is_entry]:
            pos = self.positions.get(order.symbol)
            if pos is None:
                continue
            bar = self.market.bar(order.symbol, d)
            if bar is None:
                self.stats["exit_cancelled_no_bar"] += 1
                continue
            self._close_position(pos, self._market_sell(pos, bar.open), d, "signal")
        for order in [o for o in orders if o.is_entry]:
            self._enter(order, d)

    def _enter(self, order: _Order, d: date) -> None:
        bar = self.market.bar(order.symbol, d)
        if bar is None:
            self.stats["entry_cancelled_no_bar"] += 1
            return
        if bar.open <= order.stop:
            self.stats["entry_cancelled_open_at_or_below_stop"] += 1
            return
        if bar.open >= order.target:
            self.stats["entry_cancelled_open_at_or_above_target"] += 1
            return
        qty = order.qty
        fill = self.costs.market_buy(bar.open, qty, order.adv)
        while qty > 0 and qty * fill.price + fill.commission > self.cash:
            qty = min(qty - 1, math.floor((self.cash - fill.commission) / fill.price))
            if qty > 0:
                fill = self.costs.market_buy(bar.open, qty, order.adv)
        if qty <= 0:
            self.stats["entry_cancelled_insufficient_cash"] += 1
            return
        if qty < order.qty:
            self.stats["entry_reduced_by_cash"] += 1
        self.cash -= qty * fill.price + fill.commission
        self.positions[order.symbol] = Position(
            symbol=order.symbol,
            qty=qty,
            entry_price=fill.price,
            entry_commission=fill.commission,
            entry_cost=fill.cost_vs_reference,
            entry_session=d,
            entry_decision_at=order.decision_at,
            stop=order.stop,
            target=order.target,
            confidence=order.confidence,
            reason=order.reason,
            last_close=bar.open,
            adv=order.adv,
        )
        self.entered_today.add(order.symbol)
        self.stats["entries"] += 1

    def session(self, d: date) -> None:
        for pos in list(self.positions.values()):
            bar = self.market.bar(pos.symbol, d)
            if bar is None:
                self.stats["position_days_without_bar"] += 1
                continue
            overnight = pos.symbol not in self.entered_today
            if overnight and bar.open <= pos.stop:
                self._close_position(pos, self._market_sell(pos, bar.open), d, "stop_gap")
            elif overnight and bar.open >= pos.target:
                self._close_position(
                    pos, self.costs.limit_sell(pos.target, pos.qty), d, "target_gap"
                )
            elif bar.low <= pos.stop:
                self._close_position(pos, self._market_sell(pos, pos.stop), d, "stop")
            elif bar.high >= self.costs.limit_trigger(pos.target):
                self._close_position(pos, self.costs.limit_sell(pos.target, pos.qty), d, "target")

    def close(self, d: date) -> None:
        exposure = 0.0
        for pos in self.positions.values():
            bar = self.market.bar(pos.symbol, d)
            if bar is not None:
                pos.last_close = bar.close
                pos.bars_held += 1
            exposure += pos.qty * pos.last_close
        if self.cash < -1e-6:
            raise AssertionError("cash went negative: the simulation must never borrow")
        self.equity.append(
            EquityPoint(d, self.cash + exposure, self.cash, exposure, len(self.positions))
        )

    def decide(self, d: date, decision: Decision) -> None:
        rules = self.rules
        equity = self.equity[-1].equity
        exits: list[_Order] = []
        candidates = []
        for symbol in self.symbols:
            sig = decision.signals.get(symbol)
            if sig is None or sig.action is SignalAction.HOLD:
                continue
            held = symbol in self.positions
            if sig.action is SignalAction.SELL:
                if held:
                    exits.append(_Order(symbol, False, decision.as_of))
                else:
                    self.stats["sell_ignored_no_position"] += 1
                continue
            if held:
                self.stats["buy_ignored_already_holding"] += 1
                continue
            candidates.append(sig)
        exiting = {o.symbol for o in exits}
        open_count = len(self.positions) - len(exiting)
        committed = sum(p.qty * p.last_close for s, p in self.positions.items() if s not in exiting)
        reserved = 0.0
        entries: list[_Order] = []
        for sig in sorted(candidates, key=lambda s: (-s.confidence, s.symbol)):
            if open_count >= rules.max_open_positions:
                self.stats["buy_skipped_max_open_positions"] += 1
                continue
            adv = self.market.adv.get(sig.symbol, {}).get(d)
            adv_dollar = self.market.adv_dollar.get(sig.symbol, {}).get(d)
            if not (_finite_positive(adv) and _finite_positive(adv_dollar)):
                self.stats["buy_skipped_no_volume_history"] += 1
                continue
            if adv_dollar < rules.min_avg_dollar_volume:
                self.stats["buy_skipped_below_min_dollar_volume"] += 1
                continue
            entry, stop = float(sig.entry), float(sig.stop)
            caps = {
                "risk": risk_based_quantity(
                    equity, entry, stop, rules.risk_per_trade_pct, rules.max_position_pct
                ),
                "participation": math.floor(rules.max_participation_of_adv * adv),
                "gross_exposure": math.floor(
                    max(0.0, rules.max_gross_exposure_pct * equity - committed) / entry
                ),
                # Cash not yet promised to other entries, with a cost buffer.
                "cash": math.floor(
                    max(0.0, self.cash - reserved)
                    / (entry * (1 + self.costs.market_bps(1, adv) * 2e-4) + 0.01)
                ),
            }
            binding = min(caps, key=lambda k: (caps[k], k))
            qty = caps[binding]
            if qty < 1:
                self.stats[f"buy_skipped_{binding}_limit"] += 1
                continue
            if binding != "risk":
                self.stats[f"buy_reduced_by_{binding}"] += 1
            entries.append(
                _Order(
                    sig.symbol,
                    True,
                    decision.as_of,
                    qty=qty,
                    stop=stop,
                    target=float(sig.target),
                    confidence=sig.confidence,
                    reason=sig.reason,
                    adv=float(adv),
                )
            )
            open_count += 1
            committed += qty * entry
            reserved += qty * entry * 1.01 + self.costs.commission(qty, entry)
        self.pending = exits + entries

    def liquidate(self, d: date) -> None:
        """Close what is still open at the final close, with costs."""
        for pos in list(self.positions.values()):
            self._close_position(pos, self._market_sell(pos, pos.last_close), d, "end_of_backtest")
        last = self.equity[-1]
        self.equity[-1] = EquityPoint(last.session, self.cash, self.cash, 0.0, 0)

    def warnings(self) -> list[str]:
        out = []
        if self.stats.get("position_days_without_bar"):
            out.append(
                f"{self.stats['position_days_without_bar']} position-days had no bar; "
                "those positions were marked at their last close and their stops not checked"
            )
        return out


def equity_returns(initial_capital: float, points: Sequence[EquityPoint]) -> np.ndarray:
    values = np.array([initial_capital] + [p.equity for p in points], dtype=float)
    return values[1:] / values[:-1] - 1.0
