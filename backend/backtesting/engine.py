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
   With an exit policy (``backend/strategies/exits.py``), each open position is
   also checked on the completed bar for regime, earnings, trend-invalidation
   and time exits, and its trailing stop is raised (effective next session).
   With a regime map, the regime's policy for ``d`` is applied by the risk
   engine (it can only block entries or shrink the gross-exposure limit).

Decisions never fill at the bar that produced them. Positions are long only;
SELL signals close a held position.

Every order, entry or exit, is proposed to the same ``RiskEngine`` that live
trading uses, with the portfolio as it stands at the decision time (open
positions marked at the close, orders already accepted for the next open, cash
as buying power). The engine decides whether the order is allowed and its
size; the simulation never sizes an order itself. Daily-loss and drawdown
limits are measured at each close and halt new entries; because there is no
administrator in a backtest, ``HaltPolicy`` states when a halt is assumed to be
reset. Stops and targets are protective orders placed with the entry, so their
fills are not re-approved.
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
from backend.core.config import BacktestConfig, ExitPolicyConfig
from backend.core.enums import OrderIntent, OrderSide, SignalAction
from backend.risk.engine import RiskEngine
from backend.risk.models import (
    ControlState,
    HaltReason,
    Holding,
    MarketState,
    OrderProposal,
    PendingOrder,
    PortfolioState,
    PriceSnapshot,
    RiskDecision,
    SymbolMarket,
)
from backend.strategies.base import Strategy
from backend.strategies.context import PointInTimeHistory
from backend.strategies.exits import OpenPosition, evaluate_exit


@dataclass(frozen=True)
class HaltPolicy:
    """When a risk halt is assumed to be reset in a backtest (no administrator).

    ``next_session``: cleared before the next session's decision, with the
    drawdown high-water mark re-based to the equity at that point; ``never``:
    no new entries for the rest of the backtest.
    """

    daily_loss_reset: str = "next_session"
    drawdown_reset: str = "never"

    @classmethod
    def from_config(cls, backtest: BacktestConfig) -> HaltPolicy:
        return cls(backtest.daily_loss_halt_reset, backtest.drawdown_halt_reset)

    def resets(self, reason: HaltReason) -> bool:
        value = self.daily_loss_reset if reason is HaltReason.DAILY_LOSS else self.drawdown_reset
        return value == "next_session"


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
    initial_stop: float = 0.0
    highest_close: float = 0.0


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
    exit_reason: str = "signal"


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
    risk_events: list[dict[str, Any]] = field(default_factory=list)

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
    """Per-symbol bars keyed by session date, plus causal average volumes and
    daily returns (each known at that session's close)."""

    def __init__(self, history: PointInTimeHistory, calendar: TradingCalendar, adv_window: int):
        self.calendar = calendar
        self.bars: dict[str, dict[date, _Bar]] = {}
        self.adv: dict[str, dict[date, float]] = {}
        self.adv_dollar: dict[str, dict[date, float]] = {}
        self.returns: dict[str, dict[date, float]] = {}
        self.last_date: dict[str, date | None] = {}
        first: date | None = None
        last: date | None = None
        for symbol, frame in history.frames.items():
            if len(frame) == 0:
                self.bars[symbol], self.adv[symbol], self.adv_dollar[symbol] = {}, {}, {}
                self.returns[symbol] = {}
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
            # Close-to-close returns of consecutive sessions only: a return across a
            # missing bar is unknown (NaN), as in the live risk service.
            self.returns[symbol] = {
                dates[i]: (
                    float(c[i] / c[i - 1] - 1.0)
                    if i > 0 and dates[i - 1] == calendar.previous_session(dates[i])
                    else math.nan
                )
                for i in range(len(dates))
            }
            self.last_date[symbol] = dates[-1]
            first = dates[0] if first is None else min(first, dates[0])
            last = dates[-1] if last is None else max(last, dates[-1])
        self.sessions: list[date] = calendar.sessions(first, last) if first and last else []
        self._index = {d: i for i, d in enumerate(self.sessions)}

    def bar(self, symbol: str, d: date) -> _Bar | None:
        return self.bars.get(symbol, {}).get(d)

    def last_bar(self, symbol: str, d: date) -> tuple[date, _Bar] | None:
        """The latest bar on or before ``d``."""
        bars = self.bars.get(symbol, {})
        i = self._index.get(d)
        if i is None:
            return None
        for j in range(i, max(-1, i - 10), -1):
            bar = bars.get(self.sessions[j])
            if bar is not None:
                return self.sessions[j], bar
        return None

    def return_dates(self, d: date, n: int) -> tuple[date, ...]:
        i = self._index.get(d)
        if i is None:
            return ()
        return tuple(self.sessions[max(0, i - n + 1) : i + 1])

    def return_series(self, symbol: str, dates: Sequence[date]) -> np.ndarray:
        rets = self.returns.get(symbol, {})
        return np.array([rets.get(x, np.nan) for x in dates], dtype=float)


def _finite_positive(x: float | None) -> bool:
    return x is not None and math.isfinite(x) and x > 0


class Backtester:
    def __init__(
        self,
        *,
        history: PointInTimeHistory,
        calendar: TradingCalendar,
        costs: CostModel,
        risk: RiskEngine,
        initial_capital: float,
        halts: HaltPolicy | None = None,
        exits: ExitPolicyConfig | None = None,
        regime: Mapping[date, Mapping[str, Any]] | None = None,
        earnings: Mapping[str, Sequence[date]] | None = None,
    ):
        if not initial_capital > 0:
            raise ValueError("initial capital must be positive")
        self.history = history
        self.calendar = calendar
        self.costs = costs
        self.risk = risk
        self.halts = halts or HaltPolicy()
        # Optional: exit policy, regime policy per session (keys: regime,
        # allow_new_entries, exposure_multiplier, exit_positions) and scheduled
        # earnings dates per symbol (as known in advance).
        self.exits = exits
        self.regime = regime
        self.earnings = {k: sorted(v) for k, v in (earnings or {}).items()}
        self.initial_capital = float(initial_capital)
        self.market = _Market(history, calendar, risk.config.liquidity_lookback_days)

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
            risk_events=sim.risk_events,
        )


class _Simulation:
    def __init__(self, bt: Backtester, symbols: list[str]):
        self.bt = bt
        self.costs = bt.costs
        self.risk = bt.risk
        self.halts = bt.halts
        self.market = bt.market
        self.peak = bt.initial_capital
        self.halt: HaltReason | None = None
        self.halted_on: date | None = None
        self.risk_events: list[dict[str, Any]] = []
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
            self._close_position(pos, self._market_sell(pos, bar.open), d, order.exit_reason)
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
            initial_stop=order.stop,
            highest_close=fill.price,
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
                pos.highest_close = max(pos.highest_close, bar.close)
            exposure += pos.qty * pos.last_close
        if self.cash < -1e-6:
            raise AssertionError("cash went negative: the simulation must never borrow")
        self.equity.append(
            EquityPoint(d, self.cash + exposure, self.cash, exposure, len(self.positions))
        )

    # -- decisions: every order goes through the risk engine ------------------------------

    def _update_halt(self, d: date, equity: float, sod: float) -> None:
        if self.halt is not None and self.halted_on is not None and self.halted_on < d:
            if self.halts.resets(self.halt):
                if self.halt is HaltReason.DRAWDOWN:
                    self.peak = sod  # re-based to the equity at the reset (the previous close)
                self.risk_events.append(
                    {"session": d.isoformat(), "event": "reset", "reason": self.halt.value}
                )
                self.halt, self.halted_on = None, None
        self.peak = max(self.peak, equity)

    def _portfolio(
        self, d: date, equity: float, sod: float, pending: list[PendingOrder], orders: int
    ) -> PortfolioState:
        holdings = {
            s: Holding(s, p.qty, p.entry_price, p.last_close, stop=p.stop)
            for s, p in self.positions.items()
        }
        return PortfolioState(
            as_of=self.bt.decision_time(d),
            equity=equity,
            cash=self.cash,
            buying_power=self.cash,
            start_of_day_equity=sod,
            peak_equity=self.peak,
            holdings=holdings,
            pending=tuple(pending),
            orders_today=orders,
        )

    def _market_state(self, d: date, symbols: set[str]) -> MarketState:
        nxt = self.bt.calendar.next_session(d)
        session = self.bt.calendar.session(nxt)
        # Market-on-open orders: they reach the market at the next session's open.
        dates = self.market.return_dates(d, self.risk.config.correlation_lookback_days)
        decided = self.bt.decision_time(d)
        out = {}
        for symbol in symbols:
            latest = self.market.last_bar(symbol, d)
            snap = None
            if latest is not None:
                bar_date, bar = latest
                stale = bar_date != d
                snap = PriceSnapshot(
                    bar.close,
                    self.bt.decision_time(bar_date) if not stale else decided,
                    "daily_bar",
                    stale,
                    f"no bar on {d} (latest {bar_date})" if stale else "fresh",
                )
            out[symbol] = SymbolMarket(
                price=snap,
                avg_daily_volume=self.market.adv.get(symbol, {}).get(d),
                avg_dollar_volume=self.market.adv_dollar.get(symbol, {}).get(d),
                returns=self.market.return_series(symbol, dates),
            )
        regime = self.bt.regime.get(d) if self.bt.regime is not None else None
        if self.bt.regime is not None and regime is None:
            # No regime for this session: the unknown-regime policy (no entries).
            regime = {"regime": "unknown", "allow_new_entries": False, "exposure_multiplier": 0.0}
        return MarketState(
            submit_at=session.open,
            session_open=session.open,
            session_close=session.close,
            window_start=session.open,
            window_end=session.close,
            symbols=out,
            return_dates=dates,
            regime=regime["regime"] if regime else None,
            regime_allows_entries=bool(regime["allow_new_entries"]) if regime else True,
            regime_exposure_multiplier=float(regime["exposure_multiplier"]) if regime else 1.0,
        )

    def _sessions_to_earnings(self, symbol: str, d: date) -> int | None:
        """Sessions from the next session until the next scheduled earnings date
        (0: earnings on the next session), or None if none is known."""
        cal = self.bt.calendar
        nxt = cal.next_session(d)
        for e in self.bt.earnings.get(symbol, ()):
            if e >= nxt:
                return len(cal.sessions(nxt, e)) - 1
        return None

    def _policy_exits(self, d: date) -> dict[str, str]:
        """Exits required by the exit policy at ``d``'s close; raises trailing stops."""
        policy = self.bt.exits
        if policy is None:
            return {}
        decided = self.bt.decision_time(d)
        regime = (self.bt.regime or {}).get(d) or {}
        out: dict[str, str] = {}
        for pos in list(self.positions.values()):
            frame = self.bt.history.frames.get(pos.symbol)
            if frame is None:
                continue
            end = self.bt.history.available_rows(pos.symbol, decided)
            bars = frame.iloc[max(0, end - 260) : end]
            decision = evaluate_exit(
                OpenPosition(
                    symbol=pos.symbol,
                    entry_price=pos.entry_price,
                    initial_stop=pos.initial_stop or pos.stop,
                    stop=pos.stop,
                    sessions_held=pos.bars_held,
                    highest_close=pos.highest_close or pos.entry_price,
                ),
                bars,
                policy,
                regime_exit=bool(regime.get("exit_positions")),
                sessions_to_earnings=self._sessions_to_earnings(pos.symbol, d),
            )
            if decision.new_stop is not None and decision.new_stop > pos.stop:
                pos.stop = decision.new_stop
                self.stats["trailing_stop_raised"] += 1
            if decision.exit and decision.reason:
                out[pos.symbol] = decision.reason
        return out

    def _count(self, prefix: str, decision: RiskDecision) -> None:
        if not decision.approved:
            self.stats[f"{prefix}rejected_{decision.binding_limit}"] += 1
        elif decision.binding_limit not in ("risk_per_trade", "requested", "close_position"):
            self.stats[f"{prefix}reduced_by_{decision.binding_limit}"] += 1

    def decide(self, d: date, decision: Decision) -> None:
        equity = self.equity[-1].equity
        sod = self.equity[-2].equity if len(self.equity) > 1 else self.bt.initial_capital
        self._update_halt(d, equity, sod)
        probe = self._portfolio(d, equity, sod, [], 0)
        reason = self.risk.loss_limits(probe)
        if reason is not None and self.halt is None:
            self.halt, self.halted_on = reason, d
            self.stats[f"halt_{reason.value}"] += 1
            self.risk_events.append(
                {
                    "session": d.isoformat(),
                    "event": "halt",
                    "reason": reason.value,
                    "equity": equity,
                    "reference": sod if reason is HaltReason.DAILY_LOSS else self.peak,
                }
            )
        if self.halt is not None:
            self.stats["decisions_while_halted"] += 1
        controls = ControlState(
            halted=self.halt is not None, halt_reason=self.halt and self.halt.value
        )

        sells, buys = [], []
        for symbol in self.symbols:
            sig = decision.signals.get(symbol)
            if sig is None or sig.action is SignalAction.HOLD:
                continue
            if sig.action is SignalAction.SELL:
                if symbol in self.positions:
                    sells.append(sig)
                else:
                    self.stats["sell_ignored_no_position"] += 1
            else:
                buys.append(sig)
        market = self._market_state(d, {s.symbol for s in sells + buys} | set(self.positions))
        pending: list[PendingOrder] = []
        exits: list[_Order] = []
        entries: list[_Order] = []
        for sig in sells:
            proposal = OrderProposal(
                symbol=sig.symbol,
                side=OrderSide.SELL,
                intent=OrderIntent.CLOSE,
                reference_price=(
                    float(sig.entry) if sig.entry else self.positions[sig.symbol].last_close
                ),
                idempotency_key=f"{sig.strategy}:{decision.as_of.isoformat()}:{sig.symbol}:exit",
                decided_at=decision.as_of,
                strategy=sig.strategy,
            )
            result = self.risk.evaluate(
                proposal, self._portfolio(d, equity, sod, pending, len(pending)), market, controls
            )
            self._count("exit_", result)
            if result.approved:
                exits.append(_Order(sig.symbol, False, decision.as_of))
                pos = self.positions[sig.symbol]
                pending.append(
                    PendingOrder(
                        sig.symbol,
                        OrderSide.SELL,
                        OrderIntent.CLOSE,
                        result.approved_qty,
                        pos.last_close,
                        proposal.idempotency_key,
                    )
                )
        signalled = {o.symbol for o in exits}
        for symbol, why in sorted(self._policy_exits(d).items()):
            if symbol in signalled:
                continue
            pos = self.positions[symbol]
            proposal = OrderProposal(
                symbol=symbol,
                side=OrderSide.SELL,
                intent=OrderIntent.CLOSE,
                reference_price=pos.last_close,
                idempotency_key=f"policy:{decision.as_of.isoformat()}:{symbol}:{why}",
                decided_at=decision.as_of,
                strategy="exit_policy",
            )
            result = self.risk.evaluate(
                proposal, self._portfolio(d, equity, sod, pending, len(pending)), market, controls
            )
            self._count("exit_", result)
            if result.approved:
                exits.append(_Order(symbol, False, decision.as_of, exit_reason=why))
                pending.append(
                    PendingOrder(
                        symbol,
                        OrderSide.SELL,
                        OrderIntent.CLOSE,
                        result.approved_qty,
                        pos.last_close,
                        proposal.idempotency_key,
                    )
                )
        for sig in sorted(buys, key=lambda s: (-s.confidence, s.symbol)):
            proposal = OrderProposal(
                symbol=sig.symbol,
                side=OrderSide.BUY,
                intent=OrderIntent.OPEN,
                reference_price=float(sig.entry),
                idempotency_key=f"{sig.strategy}:{decision.as_of.isoformat()}:{sig.symbol}:entry",
                decided_at=decision.as_of,
                stop=float(sig.stop),
                target=float(sig.target),
                strategy=sig.strategy,
            )
            result = self.risk.evaluate(
                proposal, self._portfolio(d, equity, sod, pending, len(pending)), market, controls
            )
            self._count("risk_", result)
            if not result.approved:
                continue
            qty = result.approved_qty
            adv = market.symbol(sig.symbol).avg_daily_volume
            entries.append(
                _Order(
                    sig.symbol,
                    True,
                    decision.as_of,
                    qty=qty,
                    stop=float(sig.stop),
                    target=float(sig.target),
                    confidence=sig.confidence,
                    reason=sig.reason,
                    adv=float(adv),
                )
            )
            pending.append(
                PendingOrder(
                    sig.symbol,
                    OrderSide.BUY,
                    OrderIntent.OPEN,
                    qty,
                    float(result.market_price),
                    proposal.idempotency_key,
                    stop=float(sig.stop),
                )
            )
        self.pending = exits + entries

    def liquidate(self, d: date) -> None:
        """Close what is still open at the final close, with costs."""
        for pos in list(self.positions.values()):
            self._close_position(pos, self._market_sell(pos, pos.last_close), d, "end_of_backtest")
        last = self.equity[-1]
        self.equity[-1] = EquityPoint(last.session, self.cash, self.cash, 0.0, 0)

    def warnings(self) -> list[str]:
        out = []
        halts = [e for e in self.risk_events if e["event"] == "halt"]
        if halts:
            first = halts[0]
            out.append(
                f"risk limits halted new entries {len(halts)} time(s); first on "
                f"{first['session']} ({first['reason']}). Exits continued"
            )
        if self.stats.get("position_days_without_bar"):
            out.append(
                f"{self.stats['position_days_without_bar']} position-days had no bar; "
                "those positions were marked at their last close and their stops not checked"
            )
        return out


def equity_returns(initial_capital: float, points: Sequence[EquityPoint]) -> np.ndarray:
    values = np.array([initial_capital] + [p.equity for p in points], dtype=float)
    return values[1:] / values[:-1] - 1.0
