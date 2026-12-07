"""Paper-trading validation program. Simulated broker, SYNTHETIC bars."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace

import pytest

from backend.brokerages.simulated import SimulatedBroker
from backend.core.enums import SignalAction
from backend.database.models import AccountSnapshot, Reconciliation
from backend.execution.validation import PaperValidation, report_markdown
from tests.fixtures.trading import sig


class PaperAccount(SimulatedBroker):
    """Stands in for a broker's paper account (anything but the simulated broker)."""

    name = "paperacct"


def _round_trip(world, calendar, market, broker=None):
    world.signals.signals = [sig(calendar, market, "AAA", "s1")]
    env = world.make(**({"broker": broker} if broker else {}))
    env.svc.run_cycle()
    world.prices["AAA"] = market["AAA"] * 1.01
    world.clock.advance(timedelta(minutes=15))
    world.signals.signals = [replace(sig(calendar, market, "AAA", "s1", SignalAction.SELL))]
    env.svc.run_cycle()
    return env


def _criterion(out, name):
    return next(c for c in out["criteria"] if c["name"] == name)


def test_simulated_results_are_kept_apart_and_never_validate(world, db, calendar, market, loaded):
    _round_trip(world, calendar, market)
    out = PaperValidation(db, loaded, world.clock).evaluate()
    assert out["results"]["simulated"]["closed_trades"] == 1
    assert out["results"]["paper"]["closed_trades"] == 0
    assert out["results"]["live"]["closed_trades"] == 0
    assert out["verdict"] == "insufficient_data"
    assert "does not enable live trading" in out["disclaimer"]
    assert "## Simulated results" in report_markdown(out)


def test_a_clean_paper_record_is_still_insufficient_until_long_enough(
    world, db, calendar, market, loaded
):
    broker = PaperAccount(clock=world.clock, calendar=calendar, price_of=world.prices)
    _round_trip(world, calendar, market, broker)
    out = PaperValidation(db, loaded, world.clock).evaluate()
    paper = out["results"]["paper"]
    assert paper["closed_trades"] == 1
    assert paper["modeled_costs"] > 0
    assert paper["net_pnl"] == pytest.approx(paper["gross_pnl"] - paper["modeled_costs"])
    assert _criterion(out, "complete_audit_records")["status"] == "met"
    assert _criterion(out, "reconciliation_success")["status"] == "met"
    assert _criterion(out, "no_unresolved_critical_issues")["status"] == "met"
    assert _criterion(out, "closed_trades")["status"] == "insufficient_data"
    assert _criterion(out, "expectancy_after_costs")["status"] == "insufficient_data"
    assert out["verdict"] == "insufficient_data"


def test_critical_issues_and_drawdown_fail_the_program(world, db, calendar, market, loaded):
    broker = PaperAccount(clock=world.clock, calendar=calendar, price_of=world.prices)
    _round_trip(world, calendar, market, broker)
    now = world.clock.now()
    with db.session() as s:
        s.add(
            Reconciliation(
                mode="paper",
                broker="paperacct",
                status="ok",
                discrepancies=[
                    {
                        "kind": "missing_stop",
                        "severity": "critical",
                        "symbol": "AAA",
                        "message": "no stop",
                    }
                ],
                triggered_by="test",
                started_at=now,
            )
        )
        for i, equity in enumerate((100_000.0, 80_000.0)):
            s.add(
                AccountSnapshot(
                    ts=now + timedelta(days=i + 1),
                    session_date=(now + timedelta(days=i + 1)).date(),
                    mode="paper",
                    source="broker:paperacct",
                    equity=equity,
                    cash=equity,
                    buying_power=equity,
                    recorded_by="test",
                    recorded_at=now,
                )
            )
    out = PaperValidation(db, loaded, world.clock).evaluate()
    assert _criterion(out, "no_unresolved_critical_issues")["status"] == "failed"
    assert _criterion(out, "max_drawdown")["status"] == "failed"
    assert out["verdict"] == "failing"


def test_modeled_costs_and_expectancy(db, loaded, world):
    v = PaperValidation(db, loaded, world.clock)
    c = loaded.config.backtest.costs
    t = SimpleNamespace(
        qty=100,
        entry_price=50.0,
        exit_price=55.0,
        realized_pnl=500.0,
        strategy="s1",
        exit_reason="exit",
    )

    def per_leg(p):
        return max(c.commission_min_per_order, c.commission_per_share * 100) + (
            100 * p * (c.half_spread_bps + c.slippage_bps) * 1e-4
        )

    assert v._modeled_cost(t) == pytest.approx(per_leg(50.0) + per_leg(55.0))
    losing = SimpleNamespace(**{**vars(t), "realized_pnl": -200.0, "exit_price": 48.0})
    stats = v._trade_stats([t, losing])
    assert stats["closed_trades"] == 2 and stats["win_rate"] == 0.5
    assert stats["expectancy_after_costs"] == pytest.approx(stats["net_pnl"] / 2)
    assert stats["by_strategy"]["s1"]["trades"] == 2
