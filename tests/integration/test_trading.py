"""Paper trading end to end against the simulated broker: cycles, the order
journal, bracket legs, exits, reconciliation, trades, halts, guards, and the
crash/restart acceptance tests (no duplicate orders after a restart mid-cycle).
All bars are SYNTHETIC."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from backend.brokerages.base import OrderRequest
from backend.brokerages.simulated import SimulatedBroker
from backend.core.cache import MemoryCache
from backend.core.config import (
    LIVE_TRADING_CONFIRMATION_PHRASE,
    load_settings,
)
from backend.core.enums import OrderIntent, OrderSide, RunStatus, SignalAction
from backend.core.errors import BrokerUnavailableError, DuplicateOrderError, LockNotAcquiredError
from backend.database.models import Order, RiskDecisionRecord, Trade, WorkerRun
from backend.database.repositories.system import AuditRepository
from backend.execution.journal import OrderContext
from backend.execution.service import CYCLE_LOCK, order_key, signal_ref
from tests.fixtures.trading import (
    NOW,
    Crash,
    crashing_broker,
    outcomes,
    rows,
    sig,
)

# -- the cycle -----------------------------------------------------------------------------


def test_a_cycle_places_brackets_and_reconciles(world, db, calendar, market):
    world.signals.signals = [
        sig(calendar, market, "AAA", "s1", confidence=0.7),
        sig(calendar, market, "BBB", "s2"),
        sig(calendar, market, "AAA", "s2", confidence=0.5),
    ]
    env = world.make()
    result = env.svc.run_cycle(triggered_by="test")
    assert result.status is RunStatus.SUCCEEDED and result.as_of == NOW
    assert outcomes(result) == [
        ("AAA", "s1", "submitted"),
        ("BBB", "s2", "submitted"),
        ("AAA", "s2", "rejected"),  # the first AAA order is pending: duplicate
    ]
    third = result.summary()["proposals"][2]
    assert third["failed"] == ["duplicate_order"]
    assert world.broker.submissions == 2

    entries = rows(db, Order, leg="entry")
    assert [(o.symbol, o.status, o.order_class, o.time_in_force) for o in entries] == [
        ("AAA", "filled", "bracket", "gtc"),
        ("BBB", "filled", "bracket", "gtc"),
    ]
    a = entries[0]
    assert a.client_order_id == order_key("paper", signal_ref(world.signals.signals[0]), NOW)
    assert a.decision_id is not None and a.signal_ref.startswith("s1:aaaaaaaaaaaa:AAA:")
    legs = rows(db, Order, parent_id=a.id)
    assert sorted(o.leg for o in legs) == ["stop_loss", "take_profit"]
    stop = next(o for o in legs if o.leg == "stop_loss")
    assert stop.stop_price >= a.stop_price  # rounded toward the entry, never away
    assert stop.status == "submitted" and stop.trade_id is not None

    trades = rows(db, Trade)
    assert [(t.symbol, t.status, t.qty) for t in trades] == [
        ("AAA", "open", a.filled_qty),
        ("BBB", "open", entries[1].filled_qty),
    ]
    decisions = rows(db, RiskDecisionRecord)
    assert {d.mode for d in decisions} == {"paper"} and len(decisions) == 3
    assert len(result.reconciliations) == 2
    run = rows(db, WorkerRun)[0]
    assert (run.kind, run.status, run.slot) == ("trading_cycle", "succeeded", NOW)
    status = env.risk.status()
    assert status["account"]["source"] == "broker:simulated"


def test_rerunning_a_slot_or_the_next_slot_sends_nothing_twice(world, calendar, market):
    world.signals.signals = [sig(calendar, market, "AAA")]
    env = world.make()
    env.svc.run_cycle()
    again = env.svc.run_cycle()
    assert outcomes(again) == [("AAA", "s1", "skipped")]
    world.clock.advance(timedelta(minutes=15))
    later = env.svc.run_cycle()
    assert later.as_of == NOW + timedelta(minutes=15)
    assert (
        later.summary()["proposals"][0]["reason"] == "an order was already placed for this signal"
    )
    assert world.broker.submissions == 1


def test_stop_out_closes_the_trade_with_its_loss(world, db, calendar, market):
    world.signals.signals = [sig(calendar, market, "AAA")]
    env = world.make()
    env.svc.run_cycle()
    world.prices["AAA"] = market["AAA"] * 0.95  # through the stop
    world.clock.advance(timedelta(minutes=5))
    rec = env.svc.reconcile("test")
    assert rec.trades_closed == 1 and rec.status == "ok"
    (trade,) = rows(db, Trade)
    stop = next(o for o in rows(db, Order) if o.leg == "stop_loss")
    target = next(o for o in rows(db, Order) if o.leg == "take_profit")
    assert (stop.status, target.status) == ("filled", "canceled")
    assert (trade.status, trade.exit_reason) == ("closed", "stop_loss")
    assert trade.exit_price == pytest.approx(world.prices["AAA"])
    assert trade.realized_pnl == pytest.approx((trade.exit_price - trade.entry_price) * trade.qty)
    assert trade.realized_pnl < 0


def test_a_sell_signal_cancels_the_legs_then_exits(world, db, calendar, market):
    world.signals.signals = [sig(calendar, market, "BBB", "s2")]
    env = world.make()
    env.svc.run_cycle()
    world.prices["BBB"] = market["BBB"] * 1.01
    world.clock.advance(timedelta(minutes=15))
    other = sig(calendar, market, "BBB", "s9", action=SignalAction.SELL)
    world.signals.signals = [other, replace(sig(calendar, market, "BBB", "s2", SignalAction.SELL))]
    result = env.svc.run_cycle()
    assert outcomes(result) == [("BBB", "s9", "skipped"), ("BBB", "s2", "submitted")]
    assert "belongs to strategy s2" in result.summary()["proposals"][0]["reason"]
    exit_ = rows(db, Order, leg="exit")[0]
    assert (exit_.side, exit_.intent, exit_.status, exit_.time_in_force) == (
        "sell",
        "close",
        "filled",
        "day",
    )
    legs = [o for o in rows(db, Order) if o.leg in ("stop_loss", "take_profit")]
    assert {o.status for o in legs} == {"canceled"}
    (trade,) = rows(db, Trade)
    assert (trade.status, trade.exit_reason) == ("closed", "exit")
    assert trade.realized_pnl == pytest.approx((trade.exit_price - trade.entry_price) * trade.qty)
    assert world.broker.get_positions() == []
    # Nothing left to sell: a further SELL is skipped.
    world.clock.advance(timedelta(minutes=15))
    assert outcomes(env.svc.run_cycle()) == [
        ("BBB", "s9", "skipped"),
        ("BBB", "s2", "skipped"),
    ]


def test_sell_without_a_position_and_untracked_positions_are_left_alone(
    world, db, calendar, market
):
    # A position placed outside this system.
    world.broker.submit_order(
        OrderRequest("manual-1", "AAA", OrderSide.BUY, OrderIntent.OPEN, 10, None, None)
    )
    world.signals.signals = [
        sig(calendar, market, "AAA", action=SignalAction.SELL),
        sig(calendar, market, "BBB", action=SignalAction.SELL),
    ]
    result = world.make().svc.run_cycle()
    reasons = [p["reason"] for p in result.summary()["proposals"]]
    assert reasons == [
        "the position was not opened by this system; not touched",
        "no long position to close",
    ]
    rec = rows(db, WorkerRun)  # the run is recorded
    assert rec[0].status == "succeeded"
    from backend.database.models import Reconciliation

    kinds = {d["kind"] for d in rows(db, Reconciliation)[-1].discrepancies}
    assert {"untracked_position", "unprotected_position"} <= kinds
    assert world.broker.submissions == 1  # only the manual order


def test_a_discrepancy_blocks_new_entries_in_that_symbol(world, db, calendar, market):
    """An unexplained position (no stop at the broker) stops new entries in that
    symbol until reconciliation is clean; other symbols trade normally."""
    world.broker.submit_order(
        OrderRequest("manual-1", "AAA", OrderSide.BUY, OrderIntent.OPEN, 10, None, None)
    )
    world.signals.signals = [sig(calendar, market, "AAA"), sig(calendar, market, "BBB")]
    result = world.make().svc.run_cycle()
    out = {p["symbol"]: p for p in result.summary()["proposals"]}
    assert out["AAA"]["outcome"] == "skipped"
    assert "discrepancy in AAA (untracked_position)" in out["AAA"]["reason"]
    assert out["BBB"]["outcome"] == "submitted"
    assert world.broker.submissions == 2  # the manual order and BBB only


# -- crash and restart (acceptance criterion) -----------------------------------------------


def test_crash_after_the_broker_accepted_the_order(world, db, calendar, market):
    """The broker has the order, the process died before storing the reply."""
    world.signals.signals = [sig(calendar, market, "AAA"), sig(calendar, market, "BBB", "s2")]
    crashing_broker(world.broker, "after_submit", Crash())
    with pytest.raises(Crash):
        world.make().svc.run_cycle()
    (row,) = rows(db, Order)
    assert row.status == "pending_submit" and world.broker.submissions == 1

    # Restart: a new process (new approval key, new gateway) on the same slot.
    world.clock.advance(timedelta(seconds=30))
    env = world.make()
    result = env.svc.run_cycle(as_of=NOW)
    assert outcomes(result) == [("AAA", "s1", "skipped"), ("BBB", "s2", "submitted")]
    assert world.broker.submissions == 2  # AAA once, BBB once
    aaa = rows(db, Order, client_order_id=row.client_order_id)[0]
    assert aaa.status == "filled" and aaa.broker_order_id is not None
    with db.session() as s:
        assert "order.found_at_broker" in {e.action for e in AuditRepository(s).list()}
    assert sorted(t.symbol for t in rows(db, Trade)) == ["AAA", "BBB"]
    # And later cycles leave it alone too.
    world.clock.advance(timedelta(minutes=15))
    env.svc.run_cycle()
    assert world.broker.submissions == 2


def test_crash_before_the_broker_call(world, db, calendar, market):
    """Journaled but never sent: settled as not submitted, then traded once."""
    world.signals.signals = [sig(calendar, market, "AAA")]
    crashing_broker(world.broker, "before_submit", Crash())
    with pytest.raises(Crash):
        world.make().svc.run_cycle()
    assert rows(db, Order)[0].status == "pending_submit" and world.broker.submissions == 0

    world.clock.advance(timedelta(seconds=30))  # inside the grace period: still unsettled
    env = world.make()
    env.svc.reconcile("test")
    assert rows(db, Order)[0].status == "pending_submit"
    # Its key was decided: the same slot sends nothing (the approval died with the
    # process), and the open journal row keeps the symbol pending.
    rerun = env.svc.run_cycle(as_of=NOW)
    assert outcomes(rerun) == [("AAA", "s1", "skipped")] and world.broker.submissions == 0

    world.clock.advance(timedelta(minutes=3))  # past the grace period
    env.svc.reconcile("test")
    first = rows(db, Order)[0]
    assert first.status == "not_submitted" and "no order" in first.error
    world.clock.advance(timedelta(minutes=15))
    later = env.svc.run_cycle()
    assert outcomes(later) == [("AAA", "s1", "submitted")]
    assert world.broker.submissions == 1


def test_a_lost_reply_is_unknown_until_reconciled(world, db, calendar, market):
    world.signals.signals = [sig(calendar, market, "AAA")]
    crashing_broker(world.broker, "after_submit", ConnectionResetError("reply lost"))
    result = world.make().svc.run_cycle()
    assert outcomes(result) == [("AAA", "s1", "failed")]
    assert "state unknown until reconciled" in result.summary()["proposals"][0]["reason"]
    assert result.status is RunStatus.PARTIAL
    # The cycle's own closing reconciliation found the order at the world.broker.
    (entry,) = rows(db, Order, leg="entry")
    assert entry.status == "filled" and "reply lost" in (entry.error or "")
    assert world.broker.submissions == 1 and len(rows(db, Trade)) == 1


def test_two_processes_cannot_send_the_same_order(world, db, calendar, market):
    world.signals.signals = [sig(calendar, market, "AAA")]
    first, second = world.make(), world.make()
    first.svc.run_cycle()
    second.svc.run_cycle(as_of=NOW)
    assert world.broker.submissions == 1
    # The journal itself refuses a client order id it already holds.
    (row,) = rows(db, Order, leg="entry")
    request = OrderRequest(
        row.client_order_id, "AAA", OrderSide.BUY, OrderIntent.OPEN, 1, 90.0, 99.0
    )

    class Approval:
        decision_id = row.decision_id
        config_sha256 = "x"
        approved_at = expires_at = NOW

    with pytest.raises(DuplicateOrderError, match="already in the journal"):
        second.svc.journal.reserve(request, Approval(), OrderContext())


def test_cycles_and_reconciliations_never_overlap(world):
    cache = MemoryCache()
    env = world.make(cache=cache)
    with cache.lock(CYCLE_LOCK):
        with pytest.raises(LockNotAcquiredError):
            env.svc.run_cycle()
        with pytest.raises(LockNotAcquiredError):
            env.svc.reconcile("test")


# -- gates and guards ------------------------------------------------------------------------


def test_no_orders_without_a_working_broker(world, db, calendar, market):
    world.signals.signals = [sig(calendar, market, "AAA")]

    class Down(SimulatedBroker):
        def get_account(self):
            raise BrokerUnavailableError("simulated", "network error")

    down = Down(clock=world.clock, calendar=calendar, price_of=world.prices)
    result = world.make(broker=down).svc.run_cycle()
    assert result.status is RunStatus.FAILED and "reconciliation failed" in result.errors[0]
    assert down.submissions == 0 and world.signals.calls == []
    from backend.database.models import Reconciliation

    rec = rows(db, Reconciliation)[0]
    assert rec.status == "failed" and "network error" in rec.error


def test_closed_market_and_blocked_accounts_place_nothing(world, calendar, market):
    world.signals.signals = [sig(calendar, market, "AAA")]
    world.clock.set(datetime(2024, 7, 13, 15, tzinfo=UTC))  # Saturday
    result = world.make().svc.run_cycle()
    assert result.skipped_reason == "the broker reports the market closed"
    world.clock.set(NOW)

    class Blocked(SimulatedBroker):
        def get_account(self):
            return replace(super().get_account(), trading_blocked=True)

    blocked = Blocked(clock=world.clock, calendar=calendar, price_of=world.prices)
    out = world.make(broker=blocked).svc.run_cycle()
    assert "cannot trade" in out.skipped_reason and blocked.submissions == 0


def test_pattern_day_trader_guard(world, calendar, market):
    world.signals.signals = [sig(calendar, market, "AAA")]

    class Small(SimulatedBroker):
        def get_account(self):
            return replace(super().get_account(), daytrade_count=3)

    small = Small(clock=world.clock, calendar=calendar, price_of=world.prices, starting_cash=20_000)
    result = world.make(broker=small).svc.run_cycle()
    assert outcomes(result) == [("AAA", "s1", "skipped")]
    assert "pattern-day-trader" in result.summary()["proposals"][0]["reason"]
    assert small.submissions == 0


def test_a_loss_snapshot_halts_new_entries(world, db, calendar, market):
    world.signals.signals = [sig(calendar, market, "AAA")]
    env = world.make()
    env.svc.run_cycle()  # opens AAA; snapshots set today's reference
    world.prices["AAA"] = market["AAA"] * 0.70  # gaps far through the stop: it fills here
    for symbol in ("BBB",):
        world.prices[symbol] = market[symbol]
    world.clock.advance(timedelta(minutes=15))
    world.signals.signals = [sig(calendar, market, "BBB")]
    result = env.svc.run_cycle()
    status = env.risk.status()
    assert status["halted"] and status["halt_reason"] == "daily_loss"
    assert outcomes(result) == [("BBB", "s1", "rejected")]
    assert "trading_halt" in result.summary()["proposals"][0]["failed"]
    assert world.broker.submissions == 1


def test_kill_switch_blocks_entries_and_exits(world, calendar, market):
    world.signals.signals = [sig(calendar, market, "AAA")]
    env = world.make()
    env.svc.run_cycle()
    env.risk.activate_kill_switch("ops", "test")
    world.clock.advance(timedelta(minutes=15))
    world.signals.signals = [
        sig(calendar, market, "AAA", action=SignalAction.SELL),
        sig(calendar, market, "BBB"),
    ]
    result = env.svc.run_cycle()
    assert outcomes(result) == [("AAA", "s1", "rejected"), ("BBB", "s1", "rejected")]
    assert world.broker.submissions == 1


def test_lost_leadership_stops_submissions(world, calendar, market):
    world.signals.signals = [sig(calendar, market, "AAA")]
    result = world.make().svc.run_cycle(can_submit=lambda: False)
    assert outcomes(result) == [("AAA", "s1", "skipped")]
    assert "lost the worker lock" in result.summary()["proposals"][0]["reason"]
    assert world.broker.submissions == 0


def test_a_rejected_order_is_journaled_and_may_be_retried(world, db, calendar, market):
    world.signals.signals = [sig(calendar, market, "AAA")]

    class Refusing(SimulatedBroker):
        refuse = True

        def _place(self, request):
            if self.refuse:
                from backend.core.errors import BrokerRejectedError

                raise BrokerRejectedError("simulated", "insufficient buying power", status_code=403)
            return super()._place(request)

    class Recorder:
        def __init__(self):
            self.kinds = []

        def emit(self, kind, title, body, **_):
            self.kinds.append(kind.value)

    events = Recorder()
    refusing = Refusing(clock=world.clock, calendar=calendar, price_of=world.prices)
    env = world.make(broker=refusing, events=events)
    result = env.svc.run_cycle()
    assert outcomes(result) == [("AAA", "s1", "failed")]
    assert rows(db, Order)[0].status == "rejected"
    assert "order_rejected" in events.kinds
    refusing.refuse = False
    world.clock.advance(timedelta(minutes=15))
    assert outcomes(env.svc.run_cycle()) == [("AAA", "s1", "submitted")]


def test_live_mode_refuses_orders_without_an_authorization(world, db, calendar, market):
    world.signals.signals = [sig(calendar, market, "AAA")]
    live = load_settings(
        _env_file=None,
        trading_mode="live",
        live_trading_enabled=True,
        live_trading_confirmation=LIVE_TRADING_CONFIRMATION_PHRASE,
        broker="alpaca",
        alpaca_live_api_key_id="LIVEKEY",
        alpaca_live_api_secret_key="LIVESECRET",
    )
    env = world.make(settings=live)
    assert env.risk.account_mode == "live"
    result = env.svc.run_cycle()
    assert result.status is RunStatus.FAILED
    assert result.skipped_reason == "live trading is not authorized"
    assert "no administrator authorization" in result.errors[0]
    assert world.broker.submissions == 0 and world.signals.calls == []


def test_portfolio_counts_open_journal_orders_as_pending(world, db, calendar, market):
    world.signals.signals = [sig(calendar, market, "AAA")]
    crashing_broker(world.broker, "before_submit", Crash())
    with pytest.raises(Crash):
        world.make().svc.run_cycle()
    env = world.make()
    state = env.svc.portfolio(world.broker.get_account(), world.broker.get_positions())
    (pending,) = state.pending
    assert pending.symbol == "AAA" and pending.price == pytest.approx(market["AAA"])
    assert state.orders_today == 1 and pending.idempotency_key in state.used_keys
    assert state.buying_power == world.broker.get_account().cash  # no margin


# -- the position exit policy in the trading loop -------------------------------------------


def _open_and_age(world, db, calendar, market, sessions_ago, *, strategy="s1", **trade_updates):
    """Open AAA through a cycle, then pretend the entry was ``sessions_ago`` sessions back."""
    world.signals.signals = [sig(calendar, market, "AAA", strategy)]
    env = world.make()
    env.svc.run_cycle()
    world.signals.signals = []
    d = calendar.local_date(NOW)
    for _ in range(sessions_ago):
        d = calendar.previous_session(d)
    with db.session() as s:
        trade = s.query(Trade).one()
        trade.entry_at = calendar.session(d).open + timedelta(minutes=30)
        for k, v in trade_updates.items():
            setattr(trade, k, v)
    world.clock.advance(timedelta(minutes=15))
    return env


def test_time_exit_closes_a_position_past_the_hard_cap(world, db, calendar, market):
    env = _open_and_age(world, db, calendar, market, 25)
    result = env.svc.run_cycle()
    (proposal,) = result.summary()["proposals"]
    assert proposal["outcome"] == "submitted" and proposal["exit_policy"] == "time_exit"
    assert proposal["strategy"] == "s1" and proposal["action"] == "sell"
    (trade,) = rows(db, Trade)
    assert trade.status == "closed"
    exit_ = rows(db, Order, leg="exit")[0]
    assert exit_.intent == "close" and "exit policy (time_exit)" in exit_.details["note"]
    assert rows(db, RiskDecisionRecord)[-1].approved
    # Decided once per completed candle: the next cycle does nothing more.
    world.clock.advance(timedelta(minutes=15))
    assert env.svc.run_cycle().summary()["proposals"] == []


def test_disabling_a_strategy_does_not_disable_its_open_position_exit(
    world,
    db,
    calendar,
    market,
    loaded,
):
    from backend.settings import PaperSettings

    env = _open_and_age(world, db, calendar, market, 25, strategy="trend_following")
    settings = PaperSettings(db, loaded, world.clock, "paper")
    settings.save(
        {"strategies": {"trend_following": {"enabled": False}}},
        0,
        "admin:test",
        "Stop new entries while preserving position management",
    )
    env.svc.config = settings.effective().config
    (proposal,) = env.svc.run_cycle().summary()["proposals"]
    assert proposal["strategy"] == "trend_following"
    assert proposal["outcome"] == "submitted" and proposal["exit_policy"] == "time_exit"
    assert not env.broker.get_positions()
    assert rows(db, Trade)[0].status == "closed"
    assert rows(db, RiskDecisionRecord)[-1].approved


def test_a_close_through_the_trailing_stop_exits(world, db, calendar, market):
    env = _open_and_age(world, db, calendar, market, 1, trailing_stop=market["AAA"] * 1.5)
    (proposal,) = env.svc.run_cycle().summary()["proposals"]
    assert proposal["exit_policy"] == "trailing_stop" and proposal["outcome"] == "submitted"


def test_no_exit_decision_on_stale_daily_data(world, db, calendar, market, loaded):
    env = _open_and_age(world, db, calendar, market, 25)
    later = NOW + timedelta(days=7)  # stored bars end 2024-07-09: a week stale
    cycle = SimpleNamespace(as_of=later, errors=[])
    assert env.svc._policy_exits(cycle, None, set()) == []
    assert "exit policy not evaluated" in cycle.errors[0]
    (trade,) = rows(db, Trade)
    assert trade.status == "open"


def test_exit_policy_can_be_turned_off_for_the_loop(world, db, calendar, market, loaded):
    exits = loaded.config.exits.model_copy(update={"apply_in_trading_loop": False})
    off = loaded.model_copy(update={"config": loaded.config.model_copy(update={"exits": exits})})
    env = _open_and_age(world, db, calendar, market, 25)
    env.svc.config = off.config
    assert env.svc.run_cycle().summary()["proposals"] == []


# -- the emergency procedure ---------------------------------------------------------------


class Resting(SimulatedBroker):
    """Entries rest at the broker unfilled while ``rest`` is set."""

    rest = True

    def _fill(self, o, price):
        if self.rest and o["side"] == "buy":
            return
        super()._fill(o, price)


def _halt(db, now):
    from backend.database.models import RiskState

    with db.session() as s:
        row = s.get(RiskState, 1)
        if row is None:
            row = RiskState(id=1, kill_switch=False, halt_details={}, updated_at=now)
            s.add(row)
        row.halted, row.halt_reason, row.halted_at = True, "drawdown", now
        row.updated_at = now


def _with_policy(env, loaded, policy):
    risk = loaded.config.risk.model_copy(update={"emergency_position_policy": policy})
    env.svc.config = loaded.config.model_copy(update={"risk": risk})


def test_kill_switch_cancels_resting_entries_and_is_audited(world, db, calendar, market):
    broker = Resting(clock=world.clock, calendar=calendar, price_of=world.prices)
    world.signals.signals = [sig(calendar, market, "AAA")]
    env = world.make(broker=broker)
    env.svc.run_cycle()
    (entry,) = rows(db, Order, leg="entry")
    assert entry.status in ("submitted", "new", "accepted")
    env.risk.activate_kill_switch("ops", "broker incident")
    out = env.svc.apply_controls("ops")
    assert out["cancelled_entries"] == ["AAA"] and out["kill_switch"] is True
    (entry,) = rows(db, Order, leg="entry")
    assert entry.status == "canceled"
    with db.session() as s:
        (event,) = AuditRepository(s).list(action="risk.emergency_procedure")
        assert event.details["cancelled_entries"] == ["AAA"]
    # Idempotent: nothing left to cancel.
    again = env.svc.apply_controls("ops")
    assert again["cancelled_entries"] == [] and again["uncancellable_entries"] == []


def test_no_emergency_procedure_while_trading_is_allowed(world, calendar, market):
    assert world.make().svc.apply_controls() is None


def test_halt_holds_positions_with_stops_by_default(world, db, calendar, market):
    world.signals.signals = [sig(calendar, market, "AAA")]
    env = world.make()
    env.svc.run_cycle()
    _halt(db, world.clock.now())
    world.signals.signals = []
    world.clock.advance(timedelta(minutes=15))
    result = env.svc.run_cycle()
    em = result.summary()["emergency"]
    assert em["halted"] and em["position_policy"] == "hold_with_stops"
    assert em["held"] == ["AAA"] and em["unprotected_positions"] == [] and em["closes"] == []
    assert world.broker.get_positions()[0].symbol == "AAA"


def test_hold_policy_reports_a_position_without_a_working_stop(world, db, calendar, market):
    world.signals.signals = [sig(calendar, market, "AAA")]
    env = world.make()
    env.svc.run_cycle()
    stop = next(o for o in rows(db, Order) if o.leg == "stop_loss")
    world.broker.cancel_order(stop.broker_order_id)
    env.svc.reconcile("test")
    _halt(db, world.clock.now())
    out = env.svc.apply_controls()
    assert out["unprotected_positions"] == ["AAA"]


def test_flatten_when_safe_closes_with_risk_checked_orders(world, db, calendar, market, loaded):
    world.signals.signals = [sig(calendar, market, "AAA")]
    env = world.make()
    env.svc.run_cycle()
    _halt(db, world.clock.now())
    _with_policy(env, loaded, "flatten_when_safe")
    world.clock.advance(timedelta(minutes=15))
    out = env.svc.apply_controls("ops")
    (close,) = out["closes"]
    assert close["symbol"] == "AAA" and close["outcome"] == "submitted"
    assert world.broker.get_positions() == []
    env.svc.reconcile("test")
    (trade,) = rows(db, Trade)
    assert trade.status == "closed"


def test_flatten_waits_for_an_open_market(world, db, calendar, market, loaded):
    world.signals.signals = [sig(calendar, market, "AAA")]
    env = world.make()
    env.svc.run_cycle()
    _halt(db, world.clock.now())
    _with_policy(env, loaded, "flatten_when_safe")
    world.clock.set(datetime(2024, 7, 11, 2, 0, tzinfo=UTC))  # 22:00 ET
    out = env.svc.apply_controls()
    assert out["closes"] == [] and out["held"] == ["AAA"]
    assert out["flatten_skipped"] == "the market is closed"
    assert world.broker.get_positions()[0].symbol == "AAA"


def test_flatten_never_runs_under_the_kill_switch(world, db, calendar, market, loaded):
    world.signals.signals = [sig(calendar, market, "AAA")]
    env = world.make()
    env.svc.run_cycle()
    env.risk.activate_kill_switch("ops", "test")
    _with_policy(env, loaded, "flatten_when_safe")
    out = env.svc.apply_controls()
    assert out["closes"] == [] and "kill switch" in out["flatten_skipped"]
