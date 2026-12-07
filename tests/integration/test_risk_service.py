"""Risk controls against the database: kill switch, automatic halts, admin reset,
account snapshots and stored dry-run decisions (SYNTHETIC bars only)."""

from __future__ import annotations

import math
from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from backend.core.clock import FixedClock
from backend.core.config import DEFAULT_TRADING_CONFIG, load_trading_config
from backend.core.enums import OrderIntent, OrderSide
from backend.core.errors import DuplicateOrderError, RiskControlStateError
from backend.database.models import AccountSnapshot, RiskDecisionRecord, RiskState
from backend.database.repositories.system import AuditRepository
from backend.database.session import Database, run_migrations
from backend.risk.engine import CHECK_ORDER
from backend.risk.service import HoldingInput, PortfolioInput, ProposalInput, RiskService
from tests.fixtures import random_walk_frame, start_for, store_frame

TODAY = date(2024, 7, 10)  # Wednesday
YESTERDAY = date(2024, 7, 9)
MORNING = datetime(2024, 7, 10, 15, 0, tzinfo=UTC)  # 11:00 ET: inside the trading window
EVENING = datetime(2024, 7, 10, 22, 0, tzinfo=UTC)  # 18:00 ET: after the close


@pytest.fixture
def loaded():
    return load_trading_config(DEFAULT_TRADING_CONFIG)


def make(db, loaded, calendar, now: datetime = EVENING) -> RiskService:
    return RiskService(db, loaded, FixedClock(now), calendar)


@pytest.fixture
def risk(db, loaded, calendar) -> RiskService:
    return make(db, loaded, calendar)


def at_close(calendar, d: date, minutes: int = 30) -> datetime:
    return calendar.session(d).close + timedelta(minutes=minutes)


def actions(db, prefix: str = "risk.") -> list[str]:
    with db.session() as s:
        return [
            e.action for e in reversed(AuditRepository(s).list()) if e.action.startswith(prefix)
        ]


# -- controls ----------------------------------------------------------------------------


def test_status_without_any_stored_state(risk):
    st = risk.status()
    assert st["kill_switch"] is False and st["halted"] is False
    assert st["trading_allowed"] is True and st["exits_allowed"] is True
    assert st["account"] is None and st["account_mode"] == "paper"
    assert st["limits"]["max_daily_loss_pct"] == 0.015
    assert st["config_sha256"] == risk.trading.sha256


def test_the_migration_seeds_the_controls_off(tmp_path):
    url = f"sqlite:///{tmp_path / 'fresh.db'}"
    run_migrations(url)
    db = Database(url)
    try:
        with db.session() as s:
            (row,) = s.scalars(select(RiskState)).all()
            assert (row.id, row.kill_switch, row.halted) == (1, False, False)
    finally:
        db.dispose()


def test_kill_switch_on_and_off_is_audited(risk, db):
    with pytest.raises(ValueError, match="reason"):
        risk.activate_kill_switch("trader1", "   ")
    st = risk.activate_kill_switch("trader1", "broker outage")
    assert st["changed"] is True and st["kill_switch"] is True
    assert st["kill_switch_by"] == "trader1" and st["kill_switch_reason"] == "broker outage"
    assert st["trading_allowed"] is False and st["exits_allowed"] is False
    # Turning it on again changes nothing and keeps the original reason.
    again = risk.activate_kill_switch("trader2", "second press")
    assert again["changed"] is False and again["kill_switch_reason"] == "broker outage"
    assert risk.controls().kill_switch is True

    off = risk.deactivate_kill_switch("admin1", "broker back; positions reconciled")
    assert off["kill_switch"] is False and off["kill_switch_reason"] is None
    with pytest.raises(RiskControlStateError, match="not active"):
        risk.deactivate_kill_switch("admin1", "again")
    assert actions(db) == ["risk.kill_switch_activated", "risk.kill_switch_deactivated"]
    with db.session() as s:
        (off_event,) = AuditRepository(s).list(action="risk.kill_switch_deactivated")
        assert off_event.actor == "admin1"
        assert off_event.details["previous"]["reason"] == "broker outage"


def test_database_refuses_inconsistent_control_rows(risk, db, clock):
    risk.activate_kill_switch("t", "test")
    with pytest.raises(IntegrityError), db.session() as s:
        row = s.get(RiskState, 1)
        row.halted = True  # a halt without a reason
    with pytest.raises(IntegrityError), db.session() as s:
        s.add(
            RiskState(
                id=2, kill_switch=False, halted=False, halt_details={}, updated_at=clock.now()
            )
        )


# -- account snapshots and automatic halts -------------------------------------------------


def snapshot(risk, equity, ts, **kw):
    return risk.record_account_snapshot(
        equity=equity,
        cash=kw.pop("cash", equity),
        buying_power=kw.pop("bp", equity),
        source="test",
        ts=ts,
        **kw,
    )


@pytest.mark.parametrize(
    ("equity", "halts"),
    [
        (98_501.0, False),  # 1.499% down: just below the 1.5% limit
        (98_500.0, True),  # exactly 1.5%: the limit is reached
        (98_499.0, True),  # just above
    ],
)
def test_daily_loss_limit_halts_trading_at_the_threshold(risk, db, calendar, equity, halts):
    snapshot(risk, 100_000.0, at_close(calendar, YESTERDAY))
    result = snapshot(risk, equity, MORNING)
    assert result.session_date == TODAY
    assert result.daily_reference_equity == 100_000.0
    assert result.daily_loss_pct == pytest.approx(1 - equity / 100_000)
    assert result.halted is halts
    assert result.halt_triggered == ("daily_loss" if halts else None)
    st = risk.status()
    assert st["halted"] is halts and st["trading_allowed"] is (not halts)
    assert st["exits_allowed"] is True  # a halt never blocks exits
    if halts:
        assert st["halt_reason"] == "daily_loss"
        assert st["halt_details"]["reference_equity"] == 100_000.0
        assert st["halt_details"]["limit_pct"] == 0.015
        assert actions(db) == ["risk.halted"]
    else:
        assert actions(db) == []


def test_a_halt_is_recorded_once_and_survives_recovery(risk, db, calendar):
    snapshot(risk, 100_000.0, at_close(calendar, YESTERDAY))
    assert snapshot(risk, 97_000.0, MORNING).halt_triggered == "daily_loss"
    later = snapshot(risk, 96_000.0, MORNING + timedelta(hours=1))
    assert later.halt_triggered is None and later.halted is True
    recovered = snapshot(risk, 101_000.0, MORNING + timedelta(hours=2))
    assert recovered.halted is True  # only an administrator clears it
    assert actions(db) == ["risk.halted"]


def test_the_daily_reference_is_the_previous_sessions_last_snapshot(risk, calendar):
    snapshot(risk, 90_000.0, at_close(calendar, date(2024, 7, 8)))
    snapshot(risk, 100_000.0, calendar.session(YESTERDAY).open + timedelta(hours=1))
    snapshot(risk, 99_000.0, at_close(calendar, YESTERDAY))  # yesterday's last reading
    pre_open = calendar.session(TODAY).open - timedelta(hours=2)  # still yesterday's day
    early = snapshot(risk, 99_500.0, pre_open)
    assert early.session_date == YESTERDAY
    today = snapshot(risk, 98_000.0, MORNING)
    assert today.daily_reference_equity == 99_500.0  # the latest before today's open
    assert today.peak_equity == 100_000.0


def test_without_an_earlier_snapshot_the_first_of_the_session_is_the_reference(risk):
    first = snapshot(risk, 50_000.0, MORNING)
    assert first.daily_reference_equity == 50_000.0 and first.daily_loss_pct == 0.0
    second = snapshot(risk, 48_900.0, MORNING + timedelta(minutes=30))
    assert second.daily_reference_equity == 50_000.0 and second.halt_triggered == "daily_loss"


@pytest.mark.parametrize(("days", "halts"), [(8, False), (9, True)])
def test_drawdown_limit_halts_across_sessions(risk, db, calendar, days, halts):
    """1% down every session never reaches the 1.5% daily limit, but the 8%
    drawdown from the peak is reached on the 9th day (0.99**8 = 0.9227,
    0.99**9 = 0.9135)."""
    first = start_for(calendar, TODAY, days + 1)
    sessions = calendar.sessions(first, TODAY)
    results = [
        snapshot(risk, 110_000.0 * 0.99**k, at_close(calendar, d, minutes=10))
        for k, d in enumerate(sessions)
    ]
    assert all(r.daily_loss_pct < 0.015 for r in results)
    assert results[-1].peak_equity == 110_000.0
    assert results[-1].halt_triggered == ("drawdown" if halts else None)
    assert risk.status()["halt_reason"] == ("drawdown" if halts else None)


def test_admin_reset_rebases_references_not_limits(risk, db, calendar):
    snapshot(risk, 100_000.0, at_close(calendar, YESTERDAY))
    snapshot(risk, 97_900.0, MORNING)
    with pytest.raises(ValueError, match="reason"):
        risk.reset_halt("admin1", "")
    st = risk.reset_halt("admin1", "reviewed: loss from a single gap, strategy paused")
    assert st["halted"] is False and st["trading_allowed"] is True
    assert st["daily_reference_session"] == TODAY.isoformat()
    assert st["daily_reference_equity"] == 97_900.0 and st["peak_equity"] == 97_900.0
    assert st["last_reset_by"] == "admin1"
    assert st["limits"]["max_daily_loss_pct"] == 0.015  # unchanged
    # A further small loss today is measured from the reset equity...
    small = snapshot(risk, 97_500.0, MORNING + timedelta(hours=1))
    assert small.daily_reference_equity == 97_900.0 and small.halted is False
    # ...and a further 2% does halt again.
    again = snapshot(risk, 95_900.0, MORNING + timedelta(hours=2))
    assert again.halt_triggered == "daily_loss"
    with db.session() as s:
        (event,) = AuditRepository(s).list(action="risk.halt_reset")
        assert event.details["previous"]["reason"] == "daily_loss"
        assert event.details["rebased"]["daily_reference_equity"] == 97_900.0
    assert actions(db) == ["risk.halted", "risk.halt_reset", "risk.halted"]


def test_reset_needs_a_halt(risk):
    with pytest.raises(RiskControlStateError, match="not halted"):
        risk.reset_halt("admin1", "nothing to reset")


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"equity": math.nan}, "finite"),
        ({"bp": -1.0}, "negative"),
        ({"positions": -1}, "negative"),
        ({"ts": EVENING + timedelta(minutes=1)}, "future"),
    ],
)
def test_snapshot_validation(risk, db, kwargs, message):
    args = {"equity": 100_000.0, "ts": MORNING, **kwargs}
    with pytest.raises(ValueError, match=message):
        snapshot(risk, args.pop("equity"), args.pop("ts"), **args)
    with db.session() as s:
        assert s.scalars(select(AccountSnapshot)).all() == []


# -- dry-run evaluations against stored bars -------------------------------------------------


@pytest.fixture
def bars(db, calendar):
    start = start_for(calendar, TODAY, 120)
    for i, symbol in enumerate(["AAPL", "MSFT", "KO"]):
        frame = random_walk_frame(calendar, 120, seed=40 + i, start=start)
        frame["volume"] *= 40  # liquid enough for the default dollar-volume floor
        store_frame(db, symbol, frame, EVENING)
    return {
        "yesterday_close": float(
            random_walk_frame(calendar, 120, seed=40, start=start)["close"].iloc[-2]
        ),
        "today_close": float(
            random_walk_frame(calendar, 120, seed=40, start=start)["close"].iloc[-1]
        ),
    }


ACCOUNT = PortfolioInput(equity=100_000.0, cash=100_000.0)


def buy(price: float, **kw) -> ProposalInput:
    return ProposalInput("aapl", OrderSide.BUY, OrderIntent.OPEN, stop=price * 0.95, **kw)


def test_dry_run_uses_only_bars_available_at_submission(db, loaded, calendar, bars):
    risk = make(db, loaded, calendar, MORNING)
    price = bars["yesterday_close"]
    out = risk.evaluate(buy(price), ACCOUNT, "trader1")
    assert out["approved"] is True and out["approved_qty"] > 0, out["failed"]
    # Today's bar completes at 16:00 ET; at 11:00 only yesterday's close is known.
    assert out["market_price"] == pytest.approx(price)
    assert out["market_price"] != pytest.approx(bars["today_close"])
    assert out["mode"] == "dry_run" and out["symbol"] == "AAPL"
    assert out["idempotency_key"].startswith("dry-run-")
    names = [c["name"] for c in out["checks"]]
    assert names == [n for n in CHECK_ORDER if n != "close_position"]
    assert all(c["passed"] for c in out["checks"])
    sym = out["market"]["symbols"]["AAPL"]
    assert sym["source"] == "daily_bar" and sym["stale"] is False
    assert sym["price_ts"] == calendar.session(YESTERDAY).close.isoformat()
    assert out["market"]["return_dates"]["count"] == loaded.config.risk.correlation_lookback_days
    assert out["portfolio"]["equity"] == 100_000.0
    # 0.5% risk / 5% stop = 10% of equity, also the position cap.
    assert out["approved_qty"] == math.floor(10_000 / price)

    stored = risk.get_decision(out["id"])
    assert stored == out
    (listed,) = risk.list_decisions(symbol="aapl")
    assert listed["id"] == out["id"] and "checks" not in listed
    assert risk.list_decisions(approved=False) == []
    with db.session() as s:
        (event,) = AuditRepository(s).list(action="risk.evaluated")
        assert event.entity_id == str(out["id"]) and event.details["approved"] is True


def test_dry_run_outside_the_trading_window_is_rejected(risk, bars):
    out = risk.evaluate(buy(bars["today_close"]), ACCOUNT, "trader1")  # 18:00 ET
    assert out["approved"] is False and out["approved_qty"] == 0
    assert "market_hours" in out["failed"]


def test_kill_switch_and_halt_apply_to_dry_runs(db, loaded, calendar, bars):
    risk = make(db, loaded, calendar, MORNING)
    price = bars["yesterday_close"]
    held = PortfolioInput(
        equity=100_000.0,
        cash=90_000.0,
        holdings=[HoldingInput("KO", 100, 60.0)],
    )
    close_ko = ProposalInput("KO", OrderSide.SELL, OrderIntent.CLOSE)

    snapshot(risk, 100_000.0, at_close(calendar, YESTERDAY))
    snapshot(risk, 97_000.0, MORNING - timedelta(minutes=5))  # halts: daily loss
    opening = risk.evaluate(buy(price), held, "trader1")
    assert opening["approved"] is False and opening["binding_limit"] == "trading_halt"
    exit_ = risk.evaluate(close_ko, held, "trader1")
    assert exit_["approved"] is True and exit_["approved_qty"] == 100  # exits stay allowed

    risk.activate_kill_switch("trader1", "stop everything")
    blocked = risk.evaluate(close_ko, held, "trader1")
    assert blocked["approved"] is False and blocked["binding_limit"] == "kill_switch"
    assert blocked["controls"]["kill_switch"] is True


def test_dry_runs_never_trip_or_clear_a_halt(db, loaded, calendar, bars):
    risk = make(db, loaded, calendar, MORNING)
    losing = PortfolioInput(equity=85_000.0, cash=85_000.0, start_of_day_equity=100_000.0)
    out = risk.evaluate(buy(bars["yesterday_close"]), losing, "trader1")
    assert out["approved"] is False and out["halt"] == "drawdown"
    assert risk.status()["halted"] is False  # only account snapshots set halts
    with db.session() as s:
        assert s.scalars(select(AccountSnapshot)).all() == []


def test_idempotency_keys(db, loaded, calendar, bars):
    risk = make(db, loaded, calendar, MORNING)
    price = bars["yesterday_close"]
    risk.evaluate(buy(price, idempotency_key="k-1"), ACCOUNT, "trader1")
    with pytest.raises(DuplicateOrderError, match="already evaluated"):
        risk.evaluate(buy(price, idempotency_key="k-1"), ACCOUNT, "trader1")
    used = PortfolioInput(equity=100_000.0, cash=100_000.0, used_keys=["k-2"])
    out = risk.evaluate(buy(price, idempotency_key="k-2"), used, "trader1")
    assert out["approved"] is False and out["binding_limit"] == "duplicate_order"
    with pytest.raises(IntegrityError), db.session() as s:
        row = s.scalars(select(RiskDecisionRecord)).first()
        s.add(
            RiskDecisionRecord(
                **{
                    c.name: getattr(row, c.name)
                    for c in RiskDecisionRecord.__table__.columns
                    if c.name != "id"
                }
            )
        )


def test_stale_and_missing_data(db, loaded, calendar):
    start = start_for(calendar, date(2024, 6, 28), 120)  # last bar 7 sessions ago
    store_frame(db, "AAPL", random_walk_frame(calendar, 120, seed=1, start=start), EVENING)
    risk = make(db, loaded, calendar, MORNING)
    stale = risk.evaluate(buy(100.0), ACCOUNT, "trader1")
    assert stale["approved"] is False and "data_freshness" in stale["failed"]
    check = next(c for c in stale["checks"] if c["name"] == "data_freshness")
    assert "stale" in check["message"]

    missing = ProposalInput("MSFT", OrderSide.BUY, OrderIntent.OPEN, stop=95.0)
    with pytest.raises(ValueError, match="no stored daily bars for MSFT"):
        risk.evaluate(missing, ACCOUNT, "trader1")
    priced = ProposalInput(
        "MSFT", OrderSide.BUY, OrderIntent.OPEN, stop=95.0, reference_price=100.0
    )
    out = risk.evaluate(priced, ACCOUNT, "trader1")
    assert out["approved"] is False and out["market_price"] is None
    assert "data_freshness" in out["failed"]


def test_old_data_is_reported_stale_not_missing(db, loaded, calendar):
    """Bars far older than the look-back windows still give a (stale) price."""
    start = start_for(calendar, date(2022, 6, 30), 120)
    frame = random_walk_frame(calendar, 120, seed=2, start=start)
    store_frame(db, "AAPL", frame, EVENING)
    risk = make(db, loaded, calendar, MORNING)
    out = risk.evaluate(buy(100.0), ACCOUNT, "trader1")  # no reference price given
    assert out["approved"] is False and out["failed"][0] == "data_freshness"
    assert out["market_price"] == pytest.approx(float(frame["close"].iloc[-1]))
    sym = out["market"]["symbols"]["AAPL"]
    assert sym["stale"] is True and "2022-06-30" in sym["reason"]
    assert sym["avg_daily_volume"] is None and sym["returns_observed"] == 0


@pytest.mark.parametrize(
    ("portfolio", "message"),
    [
        (PortfolioInput(equity=math.inf, cash=1.0), "finite"),
        (PortfolioInput(equity=1.0, cash=1.0, holdings=[HoldingInput("KO", 0, 50.0)]), "zero"),
        (
            PortfolioInput(
                equity=1.0,
                cash=1.0,
                holdings=[HoldingInput("KO", 1, 50.0), HoldingInput("ko", 2, 50.0)],
            ),
            "once",
        ),
        (PortfolioInput(equity=1.0, cash=1.0, holdings=[HoldingInput("K O", 1, 5.0)]), "ticker"),
    ],
)
def test_dry_run_input_validation(db, loaded, calendar, portfolio, message):
    risk = make(db, loaded, calendar, MORNING)
    with pytest.raises(ValueError, match=message):
        risk.evaluate(buy(100.0, reference_price=100.0), portfolio, "trader1")
