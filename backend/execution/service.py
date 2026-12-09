"""Paper (and, once authorized, live) trading: one cycle turns the strategies'
signals into risk-approved orders at the broker.

A cycle, for one decision time (``as_of``, a slot of the schedule):

1. **Gates.** Live mode: the live gate (settings + an administrator's
   authorization for this exact trading config). Then reconciliation: without a
   fresh view of the broker account no order is placed.
2. **Signals** from every enabled strategy at ``as_of``.
3. **Exits** first: a SELL from the strategy that opened a long position. The
   position's protective legs are cancelled (and the cancellation confirmed)
   before the closing order is sent, because the broker holds the shares for
   them.
4. **Entries**, highest confidence first: one risk decision per proposal, an
   order only with the engine's sealed approval, as a bracket (market entry,
   stop-loss, take-profit). The portfolio the engine sees is rebuilt from the
   broker and the journal, and every order placed in the cycle is added to it
   as pending, so a second strategy cannot open the same symbol in the cycle.
5. Reconciliation again, so fills, trades and the equity snapshot are current.

Idempotency. A proposal's key (and client order id) is derived from the mode,
the signal (strategy, parameters, symbol, bar) and ``as_of``: re-running a cycle
after a crash reproduces the same keys, the risk service refuses to decide a
key twice and the journal refuses to hold a client order id twice, so nothing is
sent twice. A signal that already led to an order (open or filled) is not acted
on again in later cycles; one that was refused may be retried.

Guards outside the risk engine (they never loosen it): the broker's clock must
say the market is open; the account must be active and not blocked; with the
pattern-day-trader guard, an account under $25,000 with 3 or more day trades
opens nothing new. No margin: buying power is capped at cash.
"""

from __future__ import annotations

import hashlib
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from datetime import time as dtime
from typing import Any

from sqlalchemy import select

from backend.brokerages.base import Broker, BrokerAccount, BrokerPosition
from backend.core.cache import Cache
from backend.core.calendar import NY, TradingCalendar
from backend.core.clock import Clock, ensure_utc
from backend.core.config import LoadedTradingConfig
from backend.core.enums import (
    Capability,
    OrderIntent,
    OrderLeg,
    OrderSide,
    OrderStatus,
    RunStatus,
    SignalAction,
)
from backend.core.errors import (
    BrokerAuthError,
    BrokerError,
    BrokerRejectedError,
    DuplicateOrderError,
    LiveTradingNotAuthorizedError,
    LockNotAcquiredError,
    RiskViolationError,
    TradingSystemError,
)
from backend.core.events import EventKind, EventSink, safe_emit
from backend.core.leader import LeaderLock
from backend.core.logging import get_logger, redact
from backend.data.history import load_daily
from backend.data.service import MarketDataService
from backend.database.models import (
    EarningsEvent,
    Instrument,
    Order,
    RiskDecisionRecord,
    SignalRecord,
    Trade,
)
from backend.database.repositories.paper_runs import active_run_id
from backend.database.repositories.system import AuditRepository
from backend.database.repositories.trading import (
    OrderRepository,
    TradeRepository,
    WorkerRunRepository,
)
from backend.database.session import Database
from backend.execution.autopilot import AutopilotService
from backend.execution.fencing import PaperConnectionFence
from backend.execution.gateway import OrderGateway
from backend.execution.journal import OrderContext, OrderJournal
from backend.execution.live_gate import LiveGate
from backend.execution.performance import PaperStrategyPerformance
from backend.execution.reconcile import Reconciler, ReconcileResult
from backend.execution.schedule import WorkerSchedule
from backend.execution.watchlist import PaperWatchlists
from backend.risk.models import Holding, OrderProposal, PendingOrder, PortfolioState, PriceSnapshot
from backend.risk.service import RiskService, json_safe
from backend.strategies.base import Signal
from backend.strategies.exits import OpenPosition, evaluate_exit
from backend.strategies.service import SignalService

log = get_logger(__name__)

CYCLE_LOCK = "trading:cycle"
CYCLE_LOCK_TTL = 15 * 60
PDT_MIN_EQUITY = 25_000.0
PDT_MAX_DAY_TRADES = 3
NOT_COUNTED = (OrderStatus.REJECTED.value, OrderStatus.NOT_SUBMITTED.value)


def signal_ref(sig: Signal) -> str:
    return (
        f"{sig.strategy}:{sig.params_hash[:12]}:{sig.symbol}:"
        f"{ensure_utc(sig.bar_ts).isoformat()}:{sig.action.value}"
    )


def order_key(mode: str, ref: str, as_of: datetime, paper_run_id: int | None = None) -> str:
    """Deterministic client order id (and risk idempotency key) for one signal in
    one cycle: re-running the cycle reproduces it, so nothing is sent twice."""
    namespace = f"|paper-run:{paper_run_id}" if mode == "paper" and paper_run_id else ""
    digest = hashlib.sha256(
        f"{mode}|{ref}|{ensure_utc(as_of).isoformat()}{namespace}".encode()
    ).hexdigest()
    return f"ats-{digest[:28]}"


@dataclass
class CycleResult:
    run_id: int
    as_of: datetime
    status: RunStatus
    mode: str
    signals_run_id: int | None = None
    signals: int = 0
    actionable: int = 0
    proposals: list[dict[str, Any]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    reconciliations: list[int] = field(default_factory=list)
    skipped_reason: str | None = None
    regime: dict[str, Any] | None = None
    emergency: dict[str, Any] | None = None
    watchlist: dict[str, Any] | None = None

    def count(self, outcome: str) -> int:
        return sum(1 for p in self.proposals if p["outcome"] == outcome)

    def summary(self) -> dict[str, Any]:
        return json_safe(
            {
                "run_id": self.run_id,
                "mode": self.mode,
                "as_of": self.as_of,
                "status": self.status.value,
                "skipped_reason": self.skipped_reason,
                "emergency": self.emergency,
                "signals_run_id": self.signals_run_id,
                "signals": self.signals,
                "actionable": self.actionable,
                "submitted": self.count("submitted"),
                "rejected": self.count("rejected"),
                "skipped": self.count("skipped"),
                "failed": self.count("failed"),
                "proposals": self.proposals,
                "reconciliations": self.reconciliations,
                "errors": self.errors,
                "regime": self.regime,
                "watchlist": self.watchlist,
            }
        )


@dataclass(frozen=True)
class PolicyExit:
    """An exit required by the position exit policy (``exits:``), decided on the
    completed daily candle. It goes through the same path as a strategy SELL:
    risk engine, protective-leg release, gateway. Duck-types the fields of
    ``Signal`` that path reads."""

    symbol: str
    strategy: str  # the strategy that opened the trade
    params_hash: str  # of the exit policy configuration
    bar_ts: datetime  # the completed candle the decision used
    entry: float  # that candle's close (reference price)
    reason: str
    exit_reason: str  # regime_exit | earnings_exit | trend_invalidation | time_exit | trailing_stop
    action: SignalAction = SignalAction.SELL
    confidence: float = 1.0


class TradingService:
    @property
    def paper_run_id(self) -> int | None:
        with self.db.session() as s:
            return active_run_id(s, self.mode, self.broker.name)

    def __init__(
        self,
        *,
        db: Database,
        trading: LoadedTradingConfig,
        clock: Clock,
        calendar: TradingCalendar,
        cache: Cache,
        risk: RiskService,
        signals: SignalService,
        market_data: MarketDataService | None,
        broker: Broker,
        live_gate: LiveGate,
        sleep: Callable[[float], None] = time.sleep,
        events: EventSink | None = None,
        regime: Any = None,
        connection_version: int = 0,
    ):
        self.db = db
        self.trading = trading
        self.config = trading.config
        self.clock = clock
        self.calendar = calendar
        self.cache = cache
        self.risk = risk
        self.signals = signals
        self.market_data = market_data
        self.broker = broker
        self.live_gate = live_gate
        self.mode = risk.account_mode
        self.sleep = sleep
        self.events = events
        self.connection_fence = PaperConnectionFence(db, clock, self.mode, connection_version)
        self._cycle_lease: ContextVar[LeaderLock | None] = ContextVar(
            "paper_cycle_lease", default=None
        )
        self.schedule = WorkerSchedule(db, self.config, calendar, self.mode)
        self.autopilot = AutopilotService(
            db,
            trading,
            clock,
            calendar,
            live_gate.settings.trading_mode.value,
            enabled=broker.paper,
            events=events,
        )
        self.performance = PaperStrategyPerformance(
            db,
            trading,
            clock,
            live_gate.settings.trading_mode.value,
            broker=broker.name,
            events=events,
        )
        self.watchlists = PaperWatchlists(
            db, trading, clock, calendar, live_gate.settings.trading_mode.value, events=events
        )
        # RegimeService (or None: no regime policy). Duck-typed: current_action().
        self.regime = regime
        self.journal = OrderJournal(db, clock, self.mode, broker.name)
        self.gateway = OrderGateway(
            broker, clock, self.journal, self.config.execution.entry_time_in_force
        )
        self.reconciler = Reconciler(
            db=db,
            trading=trading,
            clock=clock,
            broker=broker,
            journal=self.journal,
            risk=risk,
            events=events,
            guard=self._guard_connection,
        )

    def _guard_connection(self) -> None:
        lease = self._cycle_lease.get()
        if lease is not None and not lease.renew():
            raise LockNotAcquiredError(
                "The paper operation lost its lock; no further changes are allowed."
            )
        self.connection_fence.require_current()

    @contextmanager
    def _operation(self) -> Iterator[None]:
        if self.mode != "paper":
            with self.cache.lock(CYCLE_LOCK, ttl_seconds=CYCLE_LOCK_TTL):
                yield
            return
        lease = LeaderLock(self.cache, name=CYCLE_LOCK, ttl_seconds=CYCLE_LOCK_TTL)
        if not lease.acquire():
            raise LockNotAcquiredError(
                "Another trading operation is in progress. Try again shortly."
            )
        token = self._cycle_lease.set(lease)
        try:
            lease.start_heartbeat()
            self._guard_connection()
            yield
        finally:
            self._cycle_lease.reset(token)
            lease.release()

    # -- schedule ----------------------------------------------------------------------

    def slot(self, now: datetime | None = None) -> datetime | None:
        """The decision time of the cycle due at ``now``: the latest multiple of
        ``schedule.signal_interval_minutes`` since the trading-window start, or
        None outside the window (or on a day without a session)."""
        now = ensure_utc(now or self.clock.now())
        return self.schedule.slot(now)

    def _window(self, d: date) -> tuple[datetime | None, datetime | None]:
        return self.schedule.window(d)

    # -- reconciliation ----------------------------------------------------------------

    def reconcile(self, triggered_by: str = "system") -> ReconcileResult:
        """Reconcile under the cycle lock (never at the same time as a cycle)."""
        with self._operation():
            rec = self._reconcile_account(triggered_by)
            if rec.ok:
                self._emergency(triggered_by)
            return rec

    def _reconcile_account(self, actor: str) -> ReconcileResult:
        rec = self.reconciler.run(actor)
        if self.mode == "paper":
            clock_healthy = True
            if rec.status == "ok":
                try:
                    self.broker.get_clock()
                except BrokerError as exc:
                    clock_healthy = False
                    self.autopilot.broker_health(
                        clean=False,
                        failed=True,
                        reason=f"Paper broker clock unavailable: {redact(str(exc))}",
                    )
            self.autopilot.broker_health(
                clean=rec.status == "ok" and clock_healthy,
                failed=rec.status == "failed",
                reason=(
                    f"Clean reconciliation #{rec.id} confirms the paper broker is healthy."
                    if rec.status == "ok"
                    else f"Reconciliation #{rec.id} failed: {rec.error or rec.status}"
                ),
            )
            if rec.status == "ok" and clock_healthy:
                self.risk.auto_clear_daily_loss_halt()
        return rec

    def apply_controls(self, triggered_by: str = "system") -> dict[str, Any] | None:
        """Run the emergency procedure now (e.g. right after the kill switch is
        turned on), under the cycle lock. None when trading is not halted."""
        with self._operation():
            return self._emergency(triggered_by)

    # -- emergency procedure -----------------------------------------------------------

    def _emergency(
        self, triggered_by: str, can_submit: Callable[[], bool] = lambda: True
    ) -> dict[str, Any] | None:
        """While the kill switch is on or trading is halted:

        1. new entries are already refused by the risk engine;
        2. resting entry orders are cancelled (``risk.cancel_pending_entries_on_halt``);
           an entry without a broker id cannot be cancelled and is reported;
        3. open positions follow ``risk.emergency_position_policy``:
           ``hold_with_stops`` keeps them and reports any without a working stop;
           ``flatten_when_safe`` closes them with risk-checked CLOSE orders only
           when the broker says the market is open, the broker is reachable and
           the symbol has a fresh price. Never under the kill switch (which blocks
           every order). Positions that are not safe to close are held and reported;
        4. the outcome is audited and notified. Only an administrator resets a
           halt or turns the kill switch off (review).

        Repeated calls are idempotent: final orders are not touched again, and a
        close is never sent twice for the same completed candle."""
        controls = self.risk.controls()
        if not (controls.kill_switch or controls.halted):
            return None
        rcfg = self.config.risk
        out: dict[str, Any] = {
            "kill_switch": controls.kill_switch,
            "halted": controls.halted,
            "reason": controls.kill_switch_reason or controls.halt_reason,
            "cancelled_entries": [],
            "uncancellable_entries": [],
            "position_policy": rcfg.emergency_position_policy,
            "unprotected_positions": [],
            "closes": [],
            "held": [],
        }
        if rcfg.cancel_pending_entries_on_halt:
            self._cancel_entries(out)
        with self.db.session() as s:
            trades = list(TradeRepository(s).open(self.mode))
            orders = OrderRepository(s)
            for t in trades:
                stops = [
                    o
                    for o in orders.for_trade(t.id)
                    if o.leg == OrderLeg.STOP_LOSS.value and not OrderStatus(o.status).is_final
                ]
                if not stops:
                    out["unprotected_positions"].append(t.symbol)
            s.expunge_all()
        if rcfg.emergency_position_policy == "flatten_when_safe" and trades:
            self._flatten(trades, out, can_submit)
        else:
            out["held"] = sorted({t.symbol for t in trades})
        acted = (
            out["cancelled_entries"]
            or out["uncancellable_entries"]
            or out["unprotected_positions"]
            or out["closes"]
        )
        if acted:
            now = self.clock.now()
            with self.db.session() as s:
                AuditRepository(s).record(
                    triggered_by,
                    "risk.emergency_procedure",
                    now,
                    details=json_safe(out),
                )
            control_at = controls.kill_switch_reason or controls.halt_reason or ""
            lines = [
                f"Trading is {'kill-switched' if controls.kill_switch else 'halted'}: "
                f"{out['reason']}.",
                f"Entry orders cancelled: {', '.join(out['cancelled_entries']) or 'none'}.",
            ]
            if out["uncancellable_entries"]:
                lines.append(
                    "Entry orders that could not be cancelled (check the broker): "
                    + ", ".join(out["uncancellable_entries"])
                )
            if out["unprotected_positions"]:
                lines.append(
                    "Positions WITHOUT a working stop: " + ", ".join(out["unprotected_positions"])
                )
            if out["closes"]:
                lines.append(
                    "Close orders: "
                    + ", ".join(f"{c['symbol']} {c['outcome']}" for c in out["closes"])
                )
            if out["held"]:
                lines.append("Positions held: " + ", ".join(out["held"]))
            lines.append("An administrator must review and reset before trading resumes.")
            safe_emit(
                self.events,
                EventKind.EMERGENCY_SHUTDOWN,
                "Emergency procedure applied",
                "\n".join(lines),
                details=json_safe(out),
                dedup_key="emergency:"
                + hashlib.sha256(
                    f"{self.mode}|{control_at}|{sorted(out['cancelled_entries'])}|"
                    f"{sorted(out['unprotected_positions'])}|{len(out['closes'])}".encode()
                ).hexdigest()[:24],
            )
        return out

    def _cancel_entries(self, out: dict[str, Any]) -> None:
        self._guard_connection()
        with self.db.session() as s:
            entries = [
                (o.id, o.symbol, o.client_order_id, o.broker_order_id)
                for o in OrderRepository(s).open(self.mode, legs=[OrderLeg.ENTRY.value])
                if o.filled_qty == 0
            ]
        now = self.clock.now()
        for order_id, symbol, client_id, broker_id in entries:
            if not broker_id:
                out["uncancellable_entries"].append(symbol)
                continue
            try:
                self.broker.cancel_order(broker_id)
                bo = self.broker.get_order(client_id)
            except BrokerError as exc:
                log.error(
                    "could not cancel an entry order on halt",
                    extra={"symbol": symbol, "error": redact(str(exc))},
                )
                out["uncancellable_entries"].append(symbol)
                continue
            if bo is not None:
                with self.db.session() as s:
                    self.journal.apply(s, OrderRepository(s).lock(order_id), bo, now)
            if bo is not None and bo.status is OrderStatus.CANCELED:
                out["cancelled_entries"].append(symbol)
            else:
                out["uncancellable_entries"].append(symbol)

    def _flatten(
        self, trades: Sequence[Trade], out: dict[str, Any], can_submit: Callable[[], bool]
    ) -> None:
        if out["kill_switch"]:
            out["held"] = sorted({t.symbol for t in trades})
            out["flatten_skipped"] = "the kill switch blocks every order"
            return
        try:
            open_now = self.broker.get_clock().is_open
            account = self.broker.get_account()
            positions = self.broker.get_positions()
        except BrokerError as exc:
            out["held"] = sorted({t.symbol for t in trades})
            out["flatten_skipped"] = f"broker unavailable: {redact(str(exc))}"
            return
        if not open_now:
            out["held"] = sorted({t.symbol for t in trades})
            out["flatten_skipped"] = "the market is closed"
            return
        symbols = sorted({t.symbol for t in trades})
        prices, price_info = self._prices(symbols)
        state = self.portfolio(account, positions)
        market, market_info = self.risk.market_state(set(symbols), self.clock.now(), prices)
        market_info = {**market_info, "quotes": price_info}
        result = CycleResult(0, self.clock.now(), RunStatus.RUNNING, self.mode)
        open_trades = {t.symbol: t for t in trades}
        bar_ts = self.calendar.daily_bar_timestamp(
            self.calendar.last_completed_session(self.clock.now())
        )
        for sym in symbols:
            snap = market.symbol(sym).price
            if snap is None or not snap.valid or snap.stale:
                out["held"].append(sym)
                out.setdefault("held_reasons", {})[sym] = "no fresh price"
                continue
            trade = open_trades[sym]
            req = PolicyExit(
                symbol=sym,
                strategy=trade.strategy or "",
                params_hash=hashlib.sha256(b"emergency").hexdigest(),
                bar_ts=bar_ts,
                entry=float(snap.price),
                reason=f"emergency procedure: {out['reason']}",
                exit_reason="emergency",
            )
            outcome = self._exit(
                req, {}, open_trades, state, market, market_info, result, can_submit
            )
            out["closes"].append({"symbol": sym, **outcome})
            state = self._with_pending(state, outcome)

    # -- the cycle ---------------------------------------------------------------------

    def run_cycle(
        self,
        as_of: datetime | None = None,
        triggered_by: str = "system",
        can_submit: Callable[[], bool] = lambda: True,
    ) -> CycleResult:
        now = self.clock.now()
        if as_of is None:
            as_of = self.slot(now) or now
        as_of = ensure_utc(as_of)
        if as_of > now:
            raise ValueError("the decision time cannot be in the future")
        with self._operation():
            with self.db.session() as s:
                run_id = (
                    WorkerRunRepository(s)
                    .start(
                        mode=self.mode,
                        broker=self.broker.name,
                        paper_run_id=active_run_id(s, self.mode, self.broker.name),
                        kind="trading_cycle",
                        slot=as_of,
                        triggered_by=triggered_by,
                        started_at=now,
                        config_sha256=self.trading.sha256,
                    )
                    .id
                )
            result = CycleResult(run_id, as_of, RunStatus.RUNNING, self.mode)
            try:
                self._cycle(result, triggered_by, can_submit)
            except Exception as exc:
                result.status = RunStatus.FAILED
                result.errors.append(f"{type(exc).__name__}: {redact(str(exc))}")
                log.exception("trading cycle failed", extra={"run_id": run_id})
            self._finish(result, triggered_by)
            return result

    def _skip(self, result: CycleResult, reason: str) -> None:
        result.status = RunStatus.SUCCEEDED
        result.skipped_reason = reason
        log.info("trading cycle placed no orders", extra={"reason": reason})

    def _cycle(
        self, result: CycleResult, triggered_by: str, can_submit: Callable[[], bool]
    ) -> None:
        if self.mode == "paper":
            self.autopilot.sync()
        if self.mode == "live":
            try:
                self.live_gate.require()
            except LiveTradingNotAuthorizedError as exc:
                result.status = RunStatus.FAILED
                result.skipped_reason = "live trading is not authorized"
                result.errors.append(str(exc))
                return
        rec = self._reconcile_account(triggered_by)
        result.reconciliations.append(rec.id)
        if not rec.ok or rec.account is None:
            result.status = RunStatus.FAILED
            result.errors.append(f"reconciliation failed: {rec.error}")
            return
        result.emergency = self._emergency(triggered_by, can_submit)
        try:
            clock = self.broker.get_clock()
        except BrokerError as exc:
            if self.mode == "paper":
                self.autopilot.broker_health(
                    clean=False,
                    failed=True,
                    reason=f"Paper broker clock unavailable: {redact(str(exc))}",
                )
            raise
        if not clock.is_open:
            return self._skip(result, "the broker reports the market closed")
        account = rec.account
        if not account.can_trade:
            return self._skip(result, f"the broker account cannot trade ({account.status})")
        if self.mode == "paper":
            self.performance.review()
        symbols = None
        if self.mode == "paper":
            result.watchlist = self.watchlists.snapshot(self.calendar.local_date(result.as_of))
            with self.db.session() as s:
                held = [t.symbol for t in TradeRepository(s).open("paper")]
            symbols = list(dict.fromkeys([e["symbol"] for e in result.watchlist["entries"]] + held))
            if not symbols:
                result.status = RunStatus.SUCCEEDED
                self._post_reconcile(result, triggered_by)
                return

        run = self.signals.generate(as_of=result.as_of, triggered_by=triggered_by, symbols=symbols)
        result.signals_run_id = run.run_id
        result.signals = len(run.signals)
        actionable = [s for s in run.signals if s.is_actionable]
        result.actionable = len(actionable)
        regime_action = None
        if self.regime is not None:
            regime_action = self.regime.current_action(result.as_of)
            result.regime = regime_action
        strategy_exits = {s.symbol for s in actionable if s.action is SignalAction.SELL}
        policy_exits = self._policy_exits(result, regime_action, skip=strategy_exits)
        if not actionable and not policy_exits:
            result.status = RunStatus.SUCCEEDED
            self._post_reconcile(result, triggered_by)
            return
        ids = self._signal_ids(result.as_of)
        state = self.portfolio(account, rec.positions)
        with self.db.session() as s:
            open_trades = {t.symbol: t for t in TradeRepository(s).open(self.mode)}
            s.expunge_all()
        exits: list[Any] = [sig for sig in actionable if sig.action is SignalAction.SELL]
        exits += policy_exits
        entries = sorted(
            (sig for sig in actionable if sig.action is SignalAction.BUY),
            key=lambda sg: (-sg.confidence, sg.symbol, sg.strategy),
        )
        symbols = {sig.symbol for sig in (*actionable, *policy_exits)} | set(state.holdings)
        prices, price_info = self._prices(sorted(symbols))
        market, market_info = self.risk.market_state(symbols, self.clock.now(), prices)
        market_info = {**market_info, "quotes": price_info}
        if regime_action is not None:
            market = replace(
                market,
                regime=regime_action["regime"],
                regime_allows_entries=bool(regime_action["allow_new_entries"]),
                regime_exposure_multiplier=float(regime_action["exposure_multiplier"]),
            )
            market_info = {**market_info, "regime": regime_action}

        for sig in exits:
            outcome = self._exit(
                sig, ids, open_trades, state, market, market_info, result, can_submit
            )
            if isinstance(sig, PolicyExit):
                outcome["exit_policy"] = sig.exit_reason
            result.proposals.append(outcome)
            state = self._with_pending(state, outcome)
        pdt_blocked = (
            self.config.execution.pdt_guard
            and account.equity < PDT_MIN_EQUITY
            and account.daytrade_count >= PDT_MAX_DAY_TRADES
        )
        # A pre-trade discrepancy stops new entries until a reconciliation comes back
        # clean: in that symbol, or everywhere for an account-level critical one.
        # Exits are not blocked (each has its own checks and only reduces risk).
        flagged: dict[str, str] = {}
        account_problem = None
        for d in rec.discrepancies:
            if d["symbol"]:
                flagged.setdefault(d["symbol"], d["kind"])
            elif d["severity"] == "critical":
                account_problem = account_problem or d["kind"]
        for sig in entries:
            if account_problem or sig.symbol in flagged:
                kind = account_problem or flagged[sig.symbol]
                where = "the account" if account_problem else sig.symbol
                result.proposals.append(
                    self._outcome(
                        sig,
                        "skipped",
                        f"reconciliation found a discrepancy in {where} ({kind}); "
                        "no new entries there until it is resolved",
                    )
                )
                continue
            if pdt_blocked:
                result.proposals.append(
                    self._outcome(
                        sig,
                        "skipped",
                        "pattern-day-trader guard: equity under $25,000 with "
                        f"{account.daytrade_count} day trades in 5 sessions",
                    )
                )
                continue
            outcome = self._entry(sig, ids, state, market, market_info, result, can_submit)
            result.proposals.append(outcome)
            state = self._with_pending(state, outcome)
        failed = result.count("failed")
        result.status = RunStatus.PARTIAL if failed or result.errors else RunStatus.SUCCEEDED
        self._post_reconcile(result, triggered_by)

    def _policy_exits(
        self,
        result: CycleResult,
        regime_action: Mapping[str, Any] | None,
        skip: set[str],
    ) -> list[PolicyExit]:
        """Exits the position exit policy requires for this system's open long
        trades, from completed daily candles; raises (never lowers) stored trailing
        stops. A position whose daily data is missing or stale gets no decision:
        nothing is closed on data the system cannot trust (its broker stop stays)."""
        policy = self.config.exits
        if not policy.apply_in_trading_loop:
            return []
        as_of = result.as_of
        last_session = self.calendar.last_completed_session(as_of)
        nxt = self.calendar.next_session(last_session)
        regime_exit = bool(regime_action and regime_action.get("exit_positions"))
        params_hash = hashlib.sha256(
            policy.model_dump_json().encode() + b"|exit_policy"
        ).hexdigest()
        out: list[PolicyExit] = []
        with self.db.session() as s:
            trades = [
                t
                for t in TradeRepository(s).open(self.mode)
                if t.strategy and t.direction == "long" and t.symbol not in skip
            ]
            if not trades:
                return []
            symbols = sorted({t.symbol for t in trades})
            hist = load_daily(s, self.config, symbols, as_of, 300)
            earnings: dict[str, date] = {}
            for sym, d in s.execute(
                select(Instrument.symbol, EarningsEvent.report_date)
                .join(Instrument, Instrument.id == EarningsEvent.instrument_id)
                .where(Instrument.symbol.in_(symbols), EarningsEvent.report_date >= nxt)
                .order_by(EarningsEvent.report_date)
            ).all():
                earnings.setdefault(sym, d)
            for t in trades:
                frame = hist.frames.get(t.symbol)
                if frame is None or len(frame) == 0:
                    result.errors.append(f"{t.symbol}: no daily bars; exit policy not evaluated")
                    continue
                sessions = [self.calendar.local_date(ts) for ts in frame.index]
                if sessions[-1] != last_session:
                    msg = (
                        f"{t.symbol}: daily bars end {sessions[-1].isoformat()}, not "
                        f"{last_session.isoformat()}; exit policy not evaluated"
                    )
                    result.errors.append(msg)
                    safe_emit(
                        self.events,
                        EventKind.MARKET_DATA_FAILURE,
                        f"Stale daily data for open position {t.symbol}",
                        msg + ". The broker-side stop stays in place; no exit decision was "
                        "made on stale data.",
                        details={"symbol": t.symbol, "last_bar": sessions[-1].isoformat()},
                        dedup_key=f"stale-exit:{t.symbol}:{last_session.isoformat()}",
                    )
                    continue
                entry_session = self.calendar.local_date(t.entry_at)
                held = frame[[d >= entry_session for d in sessions]]
                closes = held["close"].astype(float)
                initial = t.stop_price if t.stop_price is not None else t.entry_price
                stop = max(initial, t.trailing_stop or initial)
                e_date = earnings.get(t.symbol)
                decision = evaluate_exit(
                    OpenPosition(
                        symbol=t.symbol,
                        entry_price=t.entry_price,
                        initial_stop=initial,
                        stop=stop,
                        sessions_held=len(held),
                        highest_close=float(closes.max()) if len(closes) else t.entry_price,
                    ),
                    frame.iloc[-260:],
                    policy,
                    regime_exit=regime_exit,
                    sessions_to_earnings=len(self.calendar.sessions(nxt, e_date)) - 1
                    if e_date
                    else None,
                )
                last_close = float(frame["close"].iloc[-1])
                reason, notes = decision.reason if decision.exit else None, decision.notes
                if reason is None and t.trailing_stop is not None and last_close <= t.trailing_stop:
                    reason = "trailing_stop"
                    notes = (*notes, f"close {last_close:.2f} at or below {t.trailing_stop:.2f}")
                if decision.new_stop is not None and decision.new_stop > stop and reason is None:
                    row = s.get(Trade, t.id)
                    row.trailing_stop = decision.new_stop
                    row.updated_at = self.clock.now()
                    AuditRepository(s).record(
                        "system",
                        "trade.trailing_stop_raised",
                        self.clock.now(),
                        entity_type="trade",
                        entity_id=t.id,
                        details={"symbol": t.symbol, "from": stop, "to": decision.new_stop},
                    )
                if reason is None:
                    continue
                out.append(
                    PolicyExit(
                        symbol=t.symbol,
                        strategy=t.strategy,
                        params_hash=params_hash,
                        bar_ts=frame.index[-1].to_pydatetime(),
                        entry=last_close,
                        reason=f"exit policy ({reason}): " + "; ".join(notes),
                        exit_reason=reason,
                    )
                )
        return out

    def _post_reconcile(self, result: CycleResult, triggered_by: str) -> None:
        rec = self._reconcile_account(triggered_by)
        result.reconciliations.append(rec.id)
        if not rec.ok:
            result.errors.append(f"post-trade reconciliation failed: {rec.error}")
            if result.status is RunStatus.SUCCEEDED:
                result.status = RunStatus.PARTIAL

    # -- proposals ---------------------------------------------------------------------

    @staticmethod
    def _outcome(sig: Signal, outcome: str, reason: str, **extra: Any) -> dict[str, Any]:
        return {
            "symbol": sig.symbol,
            "strategy": sig.strategy,
            "action": sig.action.value,
            "outcome": outcome,
            "reason": reason,
            **extra,
        }

    def _already_acted(self, ref: str) -> Order | None:
        with self.db.session() as s:
            row = OrderRepository(s).acted_on_signal(
                self.mode,
                ref,
                paper_run_id=active_run_id(s, self.mode, self.broker.name),
            )
            if row is not None:
                s.expunge(row)
            return row

    def _decide(
        self,
        sig: Signal,
        proposal: OrderProposal,
        state: PortfolioState,
        market: Any,
        market_info: Mapping[str, Any],
    ) -> tuple[dict[str, Any] | None, Any, dict[str, Any] | None]:
        """(decision, approval, outcome-if-stopped)."""
        try:
            decision, approval = self.risk.decide(
                proposal,
                state,
                market,
                market_info,
                broker=self.broker.name,
            )
        except DuplicateOrderError:
            return (
                None,
                None,
                self._outcome(
                    sig,
                    "skipped",
                    "already decided in an earlier run of this cycle",
                    key=proposal.idempotency_key,
                ),
            )
        if approval is None:
            return (
                decision,
                None,
                self._outcome(
                    sig,
                    "rejected",
                    f"risk engine: {decision['binding_limit']}",
                    key=proposal.idempotency_key,
                    decision_id=decision["id"],
                    failed=decision["failed"],
                ),
            )
        return decision, approval, None

    def _submit(
        self,
        sig: Signal,
        approval: Any,
        context: OrderContext,
        decision: dict[str, Any],
        can_submit: Callable[[], bool],
    ) -> dict[str, Any]:
        self._guard_connection()
        key = approval.idempotency_key
        if self.mode == "paper" and approval.intent is OrderIntent.OPEN:
            reason = self.autopilot.entry_block_reason() or self.performance.entry_block_reason(
                sig.strategy
            )
            if reason is not None:
                return self._outcome(sig, "skipped", reason, key=key)
        if not can_submit():
            return self._outcome(sig, "skipped", "this process lost the worker lock", key=key)
        try:
            ack = self.gateway.submit(approval, context)
        except Exception as exc:
            # The gateway journaled the outcome: "rejected" (nothing placed) or
            # "unknown" (reconciliation asks the broker). Either way the cycle goes
            # on, and the open journal row keeps the symbol pending.
            unknown = not isinstance(
                exc, (BrokerRejectedError, BrokerAuthError, RiskViolationError)
            )
            if isinstance(exc, BrokerRejectedError):
                safe_emit(
                    self.events,
                    EventKind.ORDER_REJECTED,
                    f"Order rejected: {approval.side.value} {approval.qty} {sig.symbol}",
                    f"The broker rejected an approved {approval.intent.value} order for "
                    f"{sig.symbol} ({self.mode}): {redact(str(exc))}",
                    details={"symbol": sig.symbol, "key": key},
                    dedup_key=f"rejected:{key}",
                )
            return self._outcome(
                sig,
                "failed",
                f"{type(exc).__name__}: {redact(str(exc))}"
                + ("; order state unknown until reconciled" if unknown else ""),
                key=key,
                decision_id=decision["id"],
                qty=approval.qty,
            )
        return self._outcome(
            sig,
            "submitted",
            "approved and sent",
            key=key,
            decision_id=decision["id"],
            qty=approval.qty,
            side=approval.side.value,
            intent=approval.intent.value,
            price=decision.get("market_price"),
            stop=approval.stop if approval.intent is OrderIntent.OPEN else None,
            broker_order_id=ack.broker_order_id,
            status=ack.status,
        )

    def _entry(
        self,
        sig: Signal,
        ids: Mapping[tuple[str, str, str], int],
        state: PortfolioState,
        market: Any,
        market_info: Mapping[str, Any],
        result: CycleResult,
        can_submit: Callable[[], bool],
    ) -> dict[str, Any]:
        source = None
        if self.mode == "paper":
            reason = self.autopilot.entry_block_reason() or self.performance.entry_block_reason(
                sig.strategy
            )
            if reason is not None:
                return self._outcome(sig, "skipped", reason)
            if result.watchlist is not None:
                source = next(
                    (
                        entry
                        for entry in result.watchlist["entries"]
                        if entry["symbol"] == sig.symbol
                    ),
                    None,
                )
            if source is None:
                return self._outcome(
                    sig, "skipped", "Symbol is not on this session's frozen watchlist."
                )
            with self.db.session() as s:
                latest = WorkerRunRepository(s).latest_gap_check("paper")
                if latest is not None and sig.symbol in latest.summary.get("data_gaps", {}):
                    return self._outcome(
                        sig,
                        "skipped",
                        "Daily data has unresolved gaps; bounded backfill did not repair them.",
                        ingestion_run_id=latest.id,
                    )
        ref = signal_ref(sig)
        if self._already_acted(ref) is not None:
            return self._outcome(sig, "skipped", "an order was already placed for this signal")
        key = order_key(self.mode, ref, result.as_of, self.paper_run_id)
        signal_id = ids.get((sig.strategy, sig.params_hash, sig.symbol))
        proposal = OrderProposal(
            symbol=sig.symbol,
            side=OrderSide.BUY,
            intent=OrderIntent.OPEN,
            reference_price=float(sig.entry),
            idempotency_key=key,
            decided_at=self.clock.now(),
            stop=float(sig.stop),
            target=float(sig.target),
            strategy=sig.strategy,
            signal_id=signal_id,
        )
        decision, approval, stopped = self._decide(sig, proposal, state, market, market_info)
        if stopped is not None:
            return stopped
        context = OrderContext(
            leg=OrderLeg.ENTRY,
            strategy=sig.strategy,
            signal_id=signal_id,
            signal_ref=ref,
            note=sig.reason[:500],
            watchlist_id=result.watchlist["id"] if result.watchlist else None,
            scanner_candidate_id=source.get("scanner_candidate_id") if source else None,
            watchlist_source={"session_date": result.watchlist["session_date"], **source}
            if result.watchlist and source
            else None,
        )
        return self._submit(sig, approval, context, decision, can_submit)

    def _exit(
        self,
        sig: Signal,
        ids: Mapping[tuple[str, str, str], int],
        open_trades: Mapping[str, Trade],
        state: PortfolioState,
        market: Any,
        market_info: Mapping[str, Any],
        result: CycleResult,
        can_submit: Callable[[], bool],
    ) -> dict[str, Any]:
        holding = state.holding(sig.symbol)
        trade = open_trades.get(sig.symbol)
        if holding is None or holding.qty <= 0:
            return self._outcome(sig, "skipped", "no long position to close")
        if trade is None:
            return self._outcome(
                sig, "skipped", "the position was not opened by this system; not touched"
            )
        if trade.strategy != sig.strategy:
            return self._outcome(
                sig, "skipped", f"the position belongs to strategy {trade.strategy}"
            )
        ref = signal_ref(sig)
        if self._already_acted(ref) is not None:
            return self._outcome(sig, "skipped", "an order was already placed for this signal")
        key = order_key(self.mode, ref, result.as_of, self.paper_run_id)
        signal_id = ids.get((sig.strategy, sig.params_hash, sig.symbol))
        price = sig.entry or holding.market_price or holding.avg_price
        proposal = OrderProposal(
            symbol=sig.symbol,
            side=OrderSide.SELL,
            intent=OrderIntent.CLOSE,
            reference_price=float(price),
            idempotency_key=key,
            decided_at=self.clock.now(),
            strategy=sig.strategy,
            signal_id=signal_id,
        )
        decision, approval, stopped = self._decide(sig, proposal, state, market, market_info)
        if stopped is not None:
            return stopped
        if not can_submit():
            return self._outcome(sig, "skipped", "this process lost the worker lock", key=key)
        released, why = self._release_protection(trade.id)
        if not released:
            return self._outcome(sig, "failed", why, key=key, decision_id=decision["id"])
        if why == "closed by a protective leg":
            return self._outcome(sig, "skipped", why, key=key, decision_id=decision["id"])
        context = OrderContext(
            leg=OrderLeg.EXIT,
            strategy=sig.strategy,
            signal_id=signal_id,
            signal_ref=ref,
            trade_id=trade.id,
            note=sig.reason[:500],
        )
        out = self._submit(sig, approval, context, decision, can_submit)
        if out["outcome"] != "submitted":
            log.error(
                "exit failed after the position's stop was cancelled: the position is "
                "unprotected until the next cycle",
                extra={"symbol": sig.symbol, "trade_id": trade.id, "error": out["reason"]},
            )
            result.errors.append(f"{sig.symbol}: position unprotected: {out['reason']}")
        return out

    def _release_protection(self, trade_id: int) -> tuple[bool, str]:
        """Cancel the trade's open stop-loss / take-profit legs and wait until the
        broker confirms. Returns (ok, note)."""
        with self.db.session() as s:
            legs = [
                (o.id, o.client_order_id, o.broker_order_id)
                for o in OrderRepository(s).for_trade(trade_id)
                if o.leg in (OrderLeg.STOP_LOSS.value, OrderLeg.TAKE_PROFIT.value)
                and not OrderStatus(o.status).is_final
                and o.broker_order_id
            ]
        if not legs:
            return True, "no protective orders open"
        for _, _, broker_id in legs:
            self._guard_connection()
            try:
                self.broker.cancel_order(broker_id)
            except BrokerError as exc:
                # "not cancelable": already filled or cancelled (one-cancels-other).
                log.info(
                    "leg not cancelled", extra={"broker_order_id": broker_id, "error": str(exc)}
                )
        deadline = time.monotonic() + self.config.execution.cancel_confirm_timeout_seconds
        while True:
            states = {}
            try:
                for _, client_id, _ in legs:
                    bo = self.broker.get_order(client_id)
                    if bo is not None:
                        states[client_id] = bo
            except BrokerError as exc:
                return False, f"could not confirm cancellation: {exc}"
            now = self.clock.now()
            with self.db.session() as s:
                repo = OrderRepository(s)
                for order_id, client_id, _ in legs:
                    if client_id in states:
                        self.journal.apply(s, repo.lock(order_id), states[client_id], now)
            if any(b.status is OrderStatus.FILLED for b in states.values()):
                return True, "closed by a protective leg"
            if len(states) == len(legs) and all(b.is_final for b in states.values()):
                return True, "protective orders cancelled"
            if time.monotonic() >= deadline:
                return False, "the broker did not confirm the cancellation of the stop in time"
            self.sleep(0.5)

    @staticmethod
    def _with_pending(state: PortfolioState, outcome: Mapping[str, Any]) -> PortfolioState:
        """The portfolio with an order just sent counted as pending, so later
        proposals in the same cycle see it."""
        if outcome["outcome"] != "submitted":
            return state
        pending = PendingOrder(
            outcome["symbol"],
            OrderSide(outcome["side"]),
            OrderIntent(outcome["intent"]),
            int(outcome["qty"]),
            float(outcome.get("price") or 0.0) or 1.0,
            outcome["key"],
            stop=outcome.get("stop"),
        )
        return PortfolioState(
            as_of=state.as_of,
            equity=state.equity,
            cash=state.cash,
            buying_power=state.buying_power,
            start_of_day_equity=state.start_of_day_equity,
            peak_equity=state.peak_equity,
            holdings=state.holdings,
            pending=(*state.pending, pending),
            orders_today=state.orders_today + 1,
            used_keys=state.used_keys | {outcome["key"]},
        )

    # -- inputs ------------------------------------------------------------------------

    def portfolio(
        self, account: BrokerAccount, positions: Sequence[BrokerPosition]
    ) -> PortfolioState:
        """The engine's view of the account: the broker's equity, cash and
        positions; the journal's unsettled entries and exits as pending; today's
        orders; the loss references the risk service measures halts against."""
        now = self.clock.now()
        daily_ref, peak = self.risk.loss_references(now)
        sod = daily_ref if daily_ref is not None else account.equity
        peak = max(peak or account.equity, account.equity)
        day = self.calendar.local_date(now)
        day_start = ensure_utc(datetime.combine(day, dtime(0, 0), tzinfo=NY))
        with self.db.session() as s:
            # The protective stop of each open trade (positions not opened by this
            # system have none and count as fully at risk in the engine).
            stops = {
                t.symbol: t.stop_price
                for t in TradeRepository(s).open(self.mode)
                if t.stop_price is not None
            }
            holdings = {
                p.symbol: Holding(
                    p.symbol,
                    int(p.qty),
                    p.avg_entry_price,
                    p.market_price or p.avg_entry_price,
                    stop=stops.get(p.symbol),
                )
                for p in positions
                if int(p.qty) != 0
            }
            repo = OrderRepository(s)
            open_rows = repo.open(self.mode, legs=(OrderLeg.ENTRY.value, OrderLeg.EXIT.value))
            entry_ids = [r.id for r in open_rows if r.intent == OrderIntent.OPEN.value]
            leg_stops = (
                dict(
                    s.execute(
                        select(Order.parent_id, Order.stop_price).where(
                            Order.parent_id.in_(entry_ids), Order.stop_price.is_not(None)
                        )
                    ).all()
                )
                if entry_ids
                else {}
            )
            decision_ids = [r.decision_id for r in open_rows if r.decision_id]
            prices = (
                dict(
                    s.execute(
                        select(RiskDecisionRecord.id, RiskDecisionRecord.market_price).where(
                            RiskDecisionRecord.id.in_(decision_ids)
                        )
                    ).all()
                )
                if decision_ids
                else {}
            )
            pending = []
            for r in open_rows:
                remaining = r.qty - r.filled_qty
                if remaining <= 0:
                    continue
                h = holdings.get(r.symbol)
                price = (
                    prices.get(r.decision_id)
                    or (h.market_price if h is not None else None)
                    or r.filled_avg_price
                    or 1.0
                )
                pending.append(
                    PendingOrder(
                        r.symbol,
                        OrderSide(r.side),
                        OrderIntent(r.intent),
                        remaining,
                        float(price),
                        r.client_order_id,
                        stop=leg_stops.get(r.id) or r.stop_price,
                    )
                )
            today = repo.created_between(self.mode, day_start, now + timedelta(seconds=1))
            orders_today = sum(1 for r in today if r.status not in NOT_COUNTED)
            used = frozenset(r.client_order_id for r in today)
        return PortfolioState(
            as_of=now,
            equity=account.equity,
            cash=account.cash,
            # No margin: never more than the cash in the account.
            buying_power=max(0.0, min(account.buying_power, account.cash)),
            start_of_day_equity=sod,
            peak_equity=peak,
            holdings=holdings,
            pending=tuple(pending),
            orders_today=orders_today,
            used_keys=used,
        )

    def _prices(self, symbols: Sequence[str]) -> tuple[dict[str, PriceSnapshot], dict[str, Any]]:
        """Live quotes, judged by the data-quality rules. Symbols without a usable
        quote fall back to the stored daily close inside the risk service."""
        if not self.config.execution.use_quotes or self.market_data is None:
            return {}, {"used": False, "reason": "quotes disabled"}
        try:
            self.market_data.registry.get(Capability.QUOTES)
        except TradingSystemError:
            return {}, {"used": False, "reason": "no quote provider configured"}
        out: dict[str, PriceSnapshot] = {}
        info: dict[str, Any] = {"used": True, "symbols": {}}
        for symbol in symbols:
            try:
                q = self.market_data.latest_quote(symbol, use_cache=False)
            except Exception as exc:  # one symbol's quote failing must not stop the cycle
                info["symbols"][symbol] = {"error": f"{type(exc).__name__}: {redact(str(exc))}"}
                continue
            price = q.quote.reference_price
            if price is None or price <= 0:
                info["symbols"][symbol] = {"error": "quote has no usable price"}
                continue
            issues = [i.code for i in q.issues]
            stale = q.is_stale or not q.usable
            out[symbol] = PriceSnapshot(
                float(price),
                q.quote.ts,
                "quote",
                stale,
                ", ".join(issues) if issues else f"{q.quote.feed_type.value} quote",
            )
            info["symbols"][symbol] = {
                "price": price,
                "ts": q.quote.ts,
                "provider": q.quote.provider,
                "stale": stale,
                "issues": issues,
            }
        return out, info

    def _signal_ids(self, as_of: datetime) -> dict[tuple[str, str, str], int]:
        with self.db.session() as s:
            rows = s.execute(
                select(
                    SignalRecord.strategy,
                    SignalRecord.params_hash,
                    Instrument.symbol,
                    SignalRecord.id,
                )
                .join(Instrument, Instrument.id == SignalRecord.instrument_id)
                .where(SignalRecord.as_of == as_of)
            ).all()
        return {(r[0], r[1], r[2]): r[3] for r in rows}

    # -- bookkeeping -------------------------------------------------------------------

    def _finish(self, result: CycleResult, triggered_by: str) -> None:
        now = self.clock.now()
        summary = result.summary()
        with self.db.session() as s:
            row = WorkerRunRepository(s).get(result.run_id)
            assert row is not None
            row.status = result.status.value
            row.summary = summary
            row.error = "; ".join(result.errors)[:4000] or None
            row.finished_at = now
            AuditRepository(s).record(
                triggered_by,
                "trading.cycle",
                now,
                "worker_run",
                result.run_id,
                {k: v for k, v in summary.items() if k != "proposals"},
            )
        log.info(
            "trading cycle finished",
            extra={k: v for k, v in summary.items() if k not in ("proposals", "errors")},
        )
        if result.proposals:
            lines = [
                f"- {p['symbol']} {p.get('action', '')} ({p['strategy']}): {p['outcome']}"
                + (f" - {p['reason']}" if p.get("reason") else "")
                for p in result.proposals
            ]
            safe_emit(
                self.events,
                EventKind.OPPORTUNITY,
                f"{result.actionable} actionable signal(s): {result.count('submitted')} "
                "order(s) submitted",
                f"Trading cycle #{result.run_id} ({self.mode}, decision time "
                f"{result.as_of.isoformat()}):\n" + "\n".join(lines) + "\n\nSignals are "
                "proposals; every order passed the risk engine. Submitted is not filled: "
                "fills are reported separately.",
                details={"run_id": result.run_id, "proposals": result.proposals},
                dedup_key=f"cycle:{self.mode}:{result.run_id}",
            )
