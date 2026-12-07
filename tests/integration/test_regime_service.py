"""Regime service against the database, point in time. SYNTHETIC bars only."""

from __future__ import annotations

import numpy as np
import pytest

from backend.core.clock import FixedClock
from backend.regime.service import RegimeService
from tests.fixtures import frame_from_closes, start_for, store_frame
from tests.fixtures.trading import LAST_SESSION, NOW

N = 300


def _store_trend(db, calendar, symbols, drift, seed=0):
    rng = np.random.default_rng(seed)
    start = start_for(calendar, LAST_SESSION, N)
    for i, symbol in enumerate(symbols):
        closes = 100 * np.exp(np.cumsum(rng.normal(drift, 0.004, N) + 0 * i))
        store_frame(db, symbol, frame_from_closes(closes, calendar, start=start), NOW)


@pytest.fixture
def svc(db, calendar, loaded):
    return RegimeService(db, loaded, FixedClock(NOW), calendar)


def test_no_index_data_is_unknown_and_blocks_entries(svc):
    result, info = svc.compute()
    assert result.regime.value == "unknown"
    assert info["policy"]["allow_new_entries"] is False
    assert "SPY" in info["missing_symbols"]
    action = svc.current_action()
    assert action["regime"] == "unknown" and action["allow_new_entries"] is False


def test_uptrend_is_recorded_once_per_session_and_flagged_synthetic(db, calendar, loaded, svc):
    u = loaded.config.universe
    _store_trend(db, calendar, [*u.market_indexes, *u.symbols, *u.sector_etfs], 0.002)
    row = svc.record()
    assert row["regime"] in ("strong_bullish", "moderate_bullish")
    assert row["synthetic_data"] is True
    assert row["session_date"] == LAST_SESSION
    again = svc.record()
    assert again["session_date"] == row["session_date"]
    assert len(svc.history()) == 1
    assert svc.latest()["regime"] == row["regime"]
    assert svc.current_action()["allow_new_entries"] is True
