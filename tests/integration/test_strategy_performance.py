"""After-cost strategy evidence on explicitly synthetic, paper-mode ledgers."""

from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import select

from backend.core.enums import SignalAction
from backend.core.errors import RiskControlStateError
from backend.database.models import AccountSnapshot, Order, PaperStrategyControl, Trade
from backend.database.repositories.system import AuditRepository
from backend.database.session import MIGRATIONS_DIR
from backend.execution.performance import PaperStrategyPerformance
from tests.fixtures.trading import sig

STRATEGY = "trend_following"


def seed_trades(db, clock, pnls, *, broker="simulated", mode="paper", baseline=100_000):
    now = clock.now()
    with db.session() as s:
        s.add(
            AccountSnapshot(
                ts=now - timedelta(days=3),
                session_date=(now - timedelta(days=3)).date(),
                mode=mode,
                source=f"broker:{broker}",
                equity=baseline,
                cash=baseline,
                buying_power=baseline,
                recorded_by="test",
                recorded_at=now,
            )
        )
        for i, pnl in enumerate(pnls):
            entry_at = now - timedelta(days=2) + timedelta(minutes=i)
            closed_at = now - timedelta(days=1) + timedelta(minutes=i)
            order = Order(
                mode=mode,
                broker=broker,
                client_order_id=f"synthetic-{uuid4().hex}",
                leg="entry",
                strategy=STRATEGY,
                symbol="ZZZ",
                side="buy",
                intent="open",
                qty=10,
                order_type="market",
                order_class="bracket",
                time_in_force="gtc",
                status="filled",
                filled_qty=10,
                filled_avg_price=50,
                created_at=entry_at,
                updated_at=entry_at,
                filled_at=entry_at,
            )
            s.add(order)
            s.flush()
            trade = Trade(
                mode=mode,
                strategy=STRATEGY,
                symbol="ZZZ",
                direction="long",
                status="closed",
                entry_order_id=order.id,
                qty=10,
                entry_price=50,
                entry_at=entry_at,
                stop_price=45,
                target_price=60,
                exit_qty=10,
                exit_price=50 + pnl / 10 if pnl is not None else None,
                realized_pnl=pnl,
                exit_reason="strategy_exit" if pnl is not None else "reconciled",
                exit_at=closed_at,
                closed_at=closed_at,
                updated_at=closed_at,
            )
            s.add(trade)
            s.flush()
            order.trade_id = trade.id


@pytest.fixture
def performance(db, loaded, world):
    cfg = loaded.config.model_copy(
        update={
            "autopilot": loaded.config.autopilot.model_copy(update={"auto_disable_strategy": True})
        }
    )
    events = []
    service = PaperStrategyPerformance(
        db,
        loaded.model_copy(update={"config": cfg}),
        world.clock,
        "paper",
        broker="simulated",
        events=SimpleNamespace(emit=lambda *args, **kw: events.append((args, kw))),
    )
    return service, events


def strategy_status(service):
    return next(s for s in service.status()["strategies"] if s["strategy"] == STRATEGY)


def test_costs_change_a_small_gross_win_to_a_loss_and_bench_once(performance, db, world, loaded):
    service, events = performance
    seed_trades(db, world.clock, [1.0] * 20)
    stats = strategy_status(service)["performance"][0]
    c = loaded.config.backtest.costs
    expected_cost = sum(
        max(c.commission_min_per_order, c.commission_per_share * 10 + c.commission_pct * 10 * p)
        + 10 * p * (c.half_spread_bps + c.slippage_bps) * 1e-4
        for p in (50, 50.1)
    )
    assert stats["trade_count"] == 20
    assert stats["expectancy_after_costs"] == pytest.approx(1 - expected_cost)
    assert stats["win_rate"] == 0 and stats["profit_factor"] == 0
    assert stats["max_drawdown_amount"] == pytest.approx(20 * (expected_cost - 1))
    service.review()
    service.review()
    assert strategy_status(service)["benched"]
    assert "auto-benched" in service.entry_block_reason(STRATEGY)
    assert len(events) == 1
    with db.session() as s:
        assert len(AuditRepository(s).list(action="autopilot.strategy_benched")) == 1


def test_incomplete_or_other_broker_records_do_not_satisfy_minimum(performance, db, world):
    service, _ = performance
    seed_trades(db, world.clock, [-1.0] * 19 + [None] * 10)
    seed_trades(db, world.clock, [-1.0] * 20, broker="alpaca")
    seed_trades(db, world.clock, [-1.0] * 20, mode="live")
    service.review()
    state = strategy_status(service)
    assert not state["benched"]
    assert state["performance"][0]["trade_count"] == 19
    assert state["performance"][0]["unpriced_closed_trades"] == 10
    service.broker = None
    groups = strategy_status(service)["performance"]
    assert {g["category"] for g in groups} == {"simulated", "paper"}
    assert sum(g["trade_count"] for g in groups) == 39


def test_drawdown_can_bench_despite_positive_expectancy(performance, db, world):
    service, _ = performance
    seed_trades(db, world.clock, [200.0, -150.0, 200.0] + [10.0] * 17, baseline=1000)
    service.review()
    state = strategy_status(service)
    assert state["performance"][0]["expectancy_after_costs"] > 0
    assert state["performance"][0]["max_drawdown_pct"] > 0.08
    assert state["benched"]


def test_human_resume_is_audited_and_requires_a_new_sample(performance, db, world):
    service, _ = performance
    seed_trades(db, world.clock, [-10.0] * 20)
    service.review()
    with pytest.raises(ValueError, match="human"):
        service.resume(STRATEGY, "system", "Automatically retry")
    service.resume(STRATEGY, "trader", "Reviewed results; gather a fresh sample")
    service.review()
    assert strategy_status(service)["enabled"]
    assert not strategy_status(service)["benched"]
    with db.session() as s:
        row = s.get(PaperStrategyControl, STRATEGY)
        assert row.review_since == world.clock.now()
        assert AuditRepository(s).list(action="autopilot.strategy_resumed")[0].actor == "trader"


def test_disabled_rule_and_live_mode_never_automatically_mutate(performance, db, world):
    service, _ = performance
    seed_trades(db, world.clock, [-10.0] * 20)
    service.config = service.config.model_copy(
        update={
            "autopilot": service.config.autopilot.model_copy(
                update={"auto_disable_strategy": False}
            )
        }
    )
    assert service.review() == []
    service.mode = "live"
    for action in (service.review, lambda: service.resume(STRATEGY, "trader", "Review complete")):
        with pytest.raises(RiskControlStateError, match="paper-only"):
            action()
    assert service.status()["mode"] == "live"
    with db.session() as s:
        assert not list(s.scalars(select(PaperStrategyControl)))


def test_bench_stops_entries_but_still_exits_protected_positions(
    performance, db, world, calendar, market
):
    env = world.make()
    world.signals.signals = [sig(calendar, market, "AAA", STRATEGY)]
    assert env.svc.run_cycle().count("submitted") == 1
    seed_trades(db, world.clock, [-10.0] * 20)
    env.svc.performance = performance[0]
    world.clock.advance(timedelta(minutes=15))
    world.signals.signals = [
        sig(calendar, market, "AAA", STRATEGY, SignalAction.SELL),
        sig(calendar, market, "BBB", STRATEGY),
    ]
    result = env.svc.run_cycle()
    assert result.count("submitted") == 1
    assert "auto-benched" in next(p for p in result.proposals if p["symbol"] == "BBB")["reason"]
    assert world.broker.get_positions() == []


def test_bench_between_approval_and_submission_sends_no_entry(
    performance, db, world, calendar, market
):
    env = world.make()
    service, _ = performance
    seed_trades(db, world.clock, [-10.0] * 20)
    decide = env.svc._decide

    def bench_after_approval(*args):
        result = decide(*args)
        service.review()
        return result

    env.svc._decide = bench_after_approval
    world.signals.signals = [sig(calendar, market, "AAA", STRATEGY)]
    result = env.svc.run_cycle()
    assert result.count("submitted") == 0
    assert "auto-benched" in result.proposals[0]["reason"]
    assert world.broker.get_positions() == []


def test_strategy_control_migration_round_trip_matches_models(db):
    cfg = Config()
    cfg.set_main_option("script_location", str(MIGRATIONS_DIR))
    cfg.set_main_option("sqlalchemy.url", db.url.replace("%", "%%"))
    command.downgrade(cfg, "0015")
    command.upgrade(cfg, "head")
    command.check(cfg)
