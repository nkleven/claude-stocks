"""Helpers for the paper-trading integration tests: a fake signal source, a
'process' (risk service + trading service sharing a database and a broker), and
signal factories. All prices are SYNTHETIC."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

from sqlalchemy import select

from backend.brokerages.simulated import SimulatedBroker
from backend.core.config import load_settings
from backend.core.enums import RunStatus, SignalAction, Timeframe
from backend.execution.live_gate import LiveGate
from backend.execution.service import TradingService
from backend.risk.service import RiskService
from backend.strategies.base import Signal
from backend.strategies.service import SignalRunResult

NOW = datetime(2024, 7, 10, 15, 0, tzinfo=UTC)  # Wednesday 11:00 ET, inside the window
LAST_SESSION = date(2024, 7, 9)


class Crash(BaseException):
    """A process dying: not an Exception, so nothing on the way up handles it."""


class Prices(dict):
    def __call__(self, symbol):
        return self.get(symbol)


class FakeSignals:
    """Stands in for the strategies: returns fixed signals at any decision time."""

    def __init__(self, signals=()):
        self.signals = list(signals)
        self.calls: list[datetime] = []

    def generate(self, *, as_of, triggered_by="system", **_):
        self.calls.append(as_of)
        return SignalRunResult(
            run_id=0,
            status=RunStatus.SUCCEEDED,
            as_of=as_of,
            signals=[replace(s, as_of=as_of) for s in self.signals],
        )


class Env:
    """One 'process': its own risk service, gateway (approval key) and journal,
    sharing the database and the broker with any other process."""

    def __init__(
        self, db, calendar, clock, broker, signals, loaded, cache, settings=None, events=None
    ):
        self.db, self.clock, self.broker, self.signals = db, clock, broker, signals
        mode = "live" if settings is not None and settings.trading_mode.value == "live" else "paper"
        self.risk = RiskService(db, loaded, clock, calendar, mode, events=events)
        settings = settings or load_settings(_env_file=None)
        self.gate = LiveGate(db, settings, loaded, clock, calendar, events=events)
        self.svc = TradingService(
            db=db,
            trading=loaded,
            clock=clock,
            calendar=calendar,
            cache=cache,
            risk=self.risk,
            signals=signals,
            market_data=None,
            broker=broker,
            live_gate=self.gate,
            sleep=lambda s: clock.advance(timedelta(seconds=s)),
            events=events,
        )


def sig(calendar, closes, symbol, strategy="s1", action=SignalAction.BUY, confidence=0.6):
    p = closes[symbol]
    levels = (p, p * 0.97, p * 1.06) if action is SignalAction.BUY else (p, p * 1.03, p * 0.94)
    return Signal(
        symbol=symbol,
        strategy=strategy,
        strategy_version="1",
        params_hash="a" * 64,
        timeframe=Timeframe.DAY_1,
        as_of=NOW,
        bar_ts=calendar.daily_bar_timestamp(LAST_SESSION),
        action=action,
        reason=f"test {action.value}",
        confidence=confidence,
        entry=levels[0],
        stop=levels[1],
        target=levels[2],
    )


def rows(db, model, **where):
    with db.session() as s:
        q = select(model).order_by(model.id)
        for k, v in where.items():
            q = q.where(getattr(model, k) == v)
        out = list(s.scalars(q))
        s.expunge_all()
        return out


def outcomes(result):
    return [(p["symbol"], p["strategy"], p["outcome"]) for p in result.summary()["proposals"]]


def crashing_broker(base: SimulatedBroker, stage: str, exc: BaseException):
    def fault(at, request):
        if at == stage:
            base.fault = None  # crash once
            raise exc

    base.fault = fault
    return base
