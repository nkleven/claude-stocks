"""Scanner service against the database. SYNTHETIC bars only; the stub strategy
stands in for a priority strategy so the expected candidates are known."""

from __future__ import annotations

import numpy as np
import pytest
from sqlalchemy import select

from backend.core.clock import FixedClock
from backend.core.enums import SignalAction
from backend.database.models import AuditEvent, EarningsEvent, Instrument
from backend.scanner.service import ScannerService
from backend.strategies.base import Signal, Strategy, StrategyParams
from tests.fixtures import frame_from_closes, start_for, store_frame
from tests.fixtures.trading import LAST_SESSION, NOW

N = 300


class AlwaysBuy(Strategy):
    name = "momentum"  # a priority-strategy name so the scanner runs it
    version = "test"
    description = "test stub: BUY on every symbol"

    def __init__(self, confidence=None):
        super().__init__(StrategyParams())
        self.conf = confidence or {}

    @property
    def required_bars(self) -> int:
        return 1

    def evaluate(self, symbol, bars, context):
        close = float(bars["close"].iloc[-1])
        return Signal(
            symbol=symbol,
            strategy=self.name,
            strategy_version=self.version,
            params_hash=self.params_hash,
            timeframe=context.timeframe,
            as_of=context.as_of,
            bar_ts=bars.index[-1].to_pydatetime(),
            action=SignalAction.BUY,
            reason=f"test setup on {symbol}",
            confidence=self.conf.get(symbol, 0.5),
            entry=close,
            stop=close * 0.95,
            target=close * 1.10,
            indicators={"close": close},
        )


def _store(db, calendar, symbol, drift, *, seed, price=100.0, volume=2_000_000.0, n=N):
    rng = np.random.default_rng(seed)
    closes = price * np.exp(np.cumsum(rng.normal(drift, 0.012, n)))
    frame = frame_from_closes(
        closes, calendar, start=start_for(calendar, LAST_SESSION, n), volumes=[volume] * n
    )
    store_frame(db, symbol, frame, NOW)


def _listing(db, symbol, **kw):
    with db.session() as s:
        inst = s.scalar(select(Instrument).where(Instrument.symbol == symbol))
        for k, v in kw.items():
            setattr(inst, k, v)


@pytest.fixture
def universe(db, calendar, loaded):
    u = loaded.config.universe
    syms = list(u.symbols)[:6]
    _store(db, calendar, u.benchmark, 0.0003, seed=99)
    for i, sym in enumerate(syms):
        _store(db, calendar, sym, 0.003 + 0.0002 * i, seed=i)
        _listing(db, sym, exchange="NASDAQ", instrument_type="CS")
    return syms


def svc(db, calendar, loaded, strategies, **kw):
    cfg = loaded.config.model_copy(
        update={
            "scanner": loaded.config.scanner.model_copy(
                update={"unknown_tradability": "allow_flagged", "min_score": 0}
            )
        }
    )
    loaded = loaded.model_copy(update={"config": cfg})
    return ScannerService(db, loaded, FixedClock(NOW), calendar, strategies, **kw)


def test_run_ranks_persists_and_explains(db, calendar, loaded, universe):
    a, b, c, d, e, f = universe
    _listing(db, b, instrument_type="ETF")  # not a common stock: excluded by the screen
    _listing(db, c, exchange="OTC")  # excluded by the screen
    with db.session() as s:
        inst = s.scalar(select(Instrument).where(Instrument.symbol == d))
        s.add(
            EarningsEvent(
                instrument_id=inst.id,
                provider="test",
                report_date=calendar.next_session(LAST_SESSION),
                ingested_at=NOW,
                updated_at=NOW,
            )
        )
    scanner = svc(db, calendar, loaded, [AlwaysBuy({a: 0.9})])
    out = scanner.run(triggered_by="tester")

    assert out["status"] == "partial"  # stored subset is not a full US market scan
    assert out["synthetic_data"] is True
    assert out["exclusions"].get("exchange_not_allowed") == 1
    assert out["exclusions"].get("earnings_soon") == 1
    assert out["exclusions"].get("not_common_stock") == 1
    symbols = [x["symbol"] for x in out["candidates"]]
    assert b not in symbols and c not in symbols and d not in symbols
    assert {e, f} <= set(symbols)
    assert [x["rank"] for x in out["candidates"]] == list(range(1, len(symbols) + 1))
    scores = [x["score"] for x in out["candidates"]]
    assert scores == sorted(scores, reverse=True)
    top = out["candidates"][0]
    assert top["stop"] < top["entry"] < top["target"]
    # Without a model the scanner never reports a probability.
    assert all(x["probability_up"] is None for x in out["candidates"])
    assert all(x["probability_kind"] == "unavailable" for x in out["candidates"])
    assert "No calibrated production model" in top["reason"]
    assert "spread_unknown" in top["flags"]
    assert top["liquidity"]["avg_dollar_volume"] > 0
    assert top["relative_strength"] is not None and top["volume_ratio"] is not None

    assert scanner.latest()["id"] == out["id"]
    assert scanner.get(out["id"])["candidate_count"] == len(symbols)
    assert scanner.symbol_history(a)[0]["session_date"] == LAST_SESSION.isoformat()
    with db.session() as s:
        assert s.scalar(select(AuditEvent).where(AuditEvent.action == "scanner.completed"))


def test_top_n_limits_candidates(db, calendar, loaded, universe):
    cfg = loaded.config.model_copy(
        update={"scanner": loaded.config.scanner.model_copy(update={"top_n": 2})}
    )
    small = loaded.model_copy(update={"config": cfg})
    out = svc(db, calendar, small, [AlwaysBuy()]).run()
    assert out["candidate_count"] == 2 and len(out["candidates"]) == 2


def test_no_data_means_no_candidates_not_guesses(db, calendar, loaded):
    out = svc(db, calendar, loaded, [AlwaysBuy()]).run()
    assert out["status"] == "failed"
    assert out["candidates"] == []
    assert out["eligible_count"] == 0
    assert out["exclusions"].get("no_data", 0) >= 1


def test_failed_run_is_recorded(db, calendar, loaded, universe):
    class Boom:
        def current_action(self, as_of):
            raise RuntimeError("boom")

    scanner = svc(db, calendar, loaded, [AlwaysBuy()], regime=Boom())
    with pytest.raises(RuntimeError):
        scanner.run()
    run = scanner.runs()[0]
    assert run["status"] == "failed" and "boom" in run["error"]
    assert scanner.latest() is None


def test_regime_is_recorded_on_the_run(db, calendar, loaded, universe):
    class Fixed:
        def current_action(self, as_of):
            return {"regime": "neutral", "allow_new_entries": True, "exposure_multiplier": 0.75}

    out = svc(db, calendar, loaded, [AlwaysBuy()], regime=Fixed()).run()
    assert out["regime"] == "neutral"
    assert "Regime neutral" in out["candidates"][0]["reason"]


def test_only_calibrated_forecasts_reach_the_ranking(db, calendar, loaded, universe):
    a = universe[0]

    class FakeAI:
        def forecast(self, symbol, as_of):
            if symbol != a:
                raise LookupError("no production model")
            return {
                "best_horizon": 10,
                "horizons": [
                    {
                        "horizon": 10,
                        "probability_up": 0.64,
                        "expected_return": 0.03,
                        "risk_adjusted_return": 0.5,
                        "expected_volatility": 0.05,
                        "model_ids": {"direction": 424242},  # unknown model: not logged
                    }
                ],
            }

    out = svc(db, calendar, loaded, [AlwaysBuy()], ai=FakeAI()).run()
    by = {x["symbol"]: x for x in out["candidates"]}
    assert by[a]["probability_up"] == 0.64 and by[a]["probability_kind"] == "calibrated"
    assert by[a]["horizon"] == 10  # primary momentum holding horizon, not AI-selected
    others = [x for s, x in by.items() if s != a]
    assert all(x["probability_up"] is None for x in others)


def test_forecast_without_models_is_stored_as_plain_json(db, calendar, loaded, universe):
    """Regression: the real forecast carries an ``as_of`` datetime even when every
    model is missing; storing it in the JSON column must not fail the run."""

    class NoModelsAI:
        def forecast(self, symbol, as_of):
            return {
                "symbol": symbol,
                "as_of": as_of,
                "best_horizon": None,
                "horizons": [
                    {
                        "horizon": h,
                        "probability_up": None,
                        "expected_return": None,
                        "model_ids": {},
                        "missing": ["direction", "forward_return"],
                        "complete": False,
                    }
                    for h in (2, 5, 10)
                ],
            }

    out = svc(db, calendar, loaded, [AlwaysBuy()], ai=NoModelsAI()).run()
    assert out["status"] == "partial"
    assert out["candidates"]
    first = out["candidates"][0]
    assert first["probability_up"] is None
    assert isinstance(first["forecast"]["as_of"], str)
