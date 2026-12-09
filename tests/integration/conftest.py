"""Fixtures for the paper-trading integration tests (SYNTHETIC bars only)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from backend.brokerages.simulated import SimulatedBroker
from backend.core.cache import MemoryCache
from backend.core.clock import FixedClock
from backend.core.config import DEFAULT_TRADING_CONFIG, load_trading_config
from tests.fixtures import random_walk_frame, start_for, store_frame
from tests.fixtures.trading import LAST_SESSION, NOW, Env, FakeSignals, Prices


@pytest.fixture
def loaded():
    return load_trading_config(DEFAULT_TRADING_CONFIG)


@pytest.fixture
def market(db, calendar):
    """SYNTHETIC daily bars for AAA and BBB up to the last completed session."""
    closes = {}
    for i, symbol in enumerate(("AAA", "BBB")):
        frame = random_walk_frame(
            calendar, 120, seed=i + 3, start=start_for(calendar, LAST_SESSION, 120)
        )
        store_frame(db, symbol, frame, NOW)
        closes[symbol] = float(frame["close"].iloc[-1])
    return closes


@pytest.fixture
def world(db, calendar, loaded, market):
    loaded = loaded.model_copy(
        update={
            "config": loaded.config.model_copy(
                update={
                    "universe": loaded.config.universe.model_copy(
                        update={"symbols": ["AAA", "BBB"]}
                    )
                }
            )
        }
    )
    clock = FixedClock(NOW)
    prices = Prices(market)
    broker = SimulatedBroker(clock=clock, calendar=calendar, price_of=prices, starting_cash=100_000)
    signals = FakeSignals()

    def make(**kw):
        return Env(
            db,
            calendar,
            clock,
            kw.pop("broker", broker),
            kw.pop("signals", signals),
            loaded,
            kw.pop("cache", MemoryCache()),
            **kw,
        )

    return SimpleNamespace(make=make, clock=clock, prices=prices, broker=broker, signals=signals)
