"""The paper-only claude_trader strategy, with the Claude API faked.

No test calls the real API. Bars, news, scans and decisions are SYNTHETIC.
The fixture clock is Wednesday 2024-07-10 18:00 ET, after the close: the data
session is 2024-07-10 and decisions apply to Thursday 2024-07-11.
"""

from __future__ import annotations

import json
import math
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import anthropic
import httpx2
import pytest
from sqlalchemy import select

from backend.core.config import (
    DEFAULT_TRADING_CONFIG,
    LoadedTradingConfig,
    StrategyEntry,
    TradingConfig,
    load_trading_config,
)
from backend.core.credential_settings import saved_paper_settings
from backend.core.credentials import CredentialSnapshot, SavedCredential
from backend.core.enums import ConfidenceKind, SignalAction, TradingMode
from backend.core.errors import ConfigurationError
from backend.core.events import EventKind
from backend.database.models import (
    AccountSnapshot,
    ClaudeTraderCall,
    MarketRegimeRecord,
    NewsArticle,
    NewsArticleSymbol,
    ScannerCandidate,
    ScannerRun,
)
from backend.llm.client import ClaudeClient, LLMResult, LLMUsage
from backend.llm.prompt import DECISION_SCHEMA
from backend.strategies.claude_trader.context import ContextBuilder
from backend.strategies.claude_trader.service import NO_KEY, ClaudeTraderService
from backend.strategies.claude_trader.strategy import (
    NOT_PAPER,
    ClaudeTraderStrategy,
    StoredPlan,
)
from backend.strategies.claude_trader.validation import SymbolFacts, validate_decisions
from backend.strategies.registry import build_strategies
from backend.strategies.service import SignalService
from tests.fixtures import frame_from_closes, start_for, store_frame

LAST = date(2024, 7, 10)
NEXT = date(2024, 7, 11)
SYMBOLS = ("AAPL", "MSFT")
# Thursday 2024-07-11, 11:00 ET: a trading-cycle decision time in the next session.
CYCLE = datetime(2024, 7, 11, 15, 0, tzinfo=UTC)


# -- helpers --------------------------------------------------------------------------------


def loaded(enabled: bool = True, **params: Any) -> LoadedTradingConfig:
    base = load_trading_config(DEFAULT_TRADING_CONFIG).config.model_dump()
    entry = base["strategies"]["claude_trader"]
    base["strategies"]["claude_trader"] = {
        "enabled": enabled,
        "params": {**entry["params"], **params},
    }
    return LoadedTradingConfig(
        config=TradingConfig.model_validate(base), path="test", sha256="t" * 64
    )


def closes(n: int = 80, start: float = 100.0) -> list[float]:
    # A gentle uptrend with a small wiggle: ATR > 0, not extended above SMA20.
    return [start * (1 + 0.0005 * i) + 0.6 * math.sin(i) for i in range(n)]


def seed_market(db, clock, calendar, *, scan_at: datetime | None = None) -> None:
    first = start_for(calendar, LAST, 80)
    for i, symbol in enumerate(SYMBOLS):
        store_frame(
            db,
            symbol,
            frame_from_closes(closes(start=100 + 50 * i), calendar, start=first),
            clock.now(),
        )
    with db.session() as s:
        run = ScannerRun(
            as_of=scan_at or clock.now() - timedelta(minutes=30),
            session_date=LAST,
            status="succeeded",
            triggered_by="test",
            config_sha256="t" * 64,
            created_at=clock.now(),
            finished_at=clock.now(),
            candidate_count=2,
            synthetic_data=True,
        )
        s.add(run)
        s.flush()
        for rank, symbol in enumerate(SYMBOLS, 1):
            s.add(
                ScannerCandidate(
                    run_id=run.id,
                    rank=rank,
                    symbol=symbol,
                    price=100,
                    bar_ts=clock.now(),
                    strategy="momentum",
                    score=80 - rank,
                    entry=100,
                    stop=95,
                    target=110,
                    risk_reward=2,
                    holding_sessions=5,
                    indicators={"components": {"trend": 15, "momentum": 12}, "chart": [1] * 300},
                    forecast={
                        "probability_up": 0.55,
                        "calibrated": False,
                        "warnings": ["uncalibrated"],
                    },
                    reason="SYNTHETIC test candidate",
                )
            )


def snapshot_of(user: str) -> dict[str, Any]:
    return json.loads(user.split("\n\n", 1)[1])


def buy_for(snapshot: dict[str, Any], symbol: str, *, stop_atr: float = 2.0, confidence=0.7):
    daily = snapshot["candidates"][symbol]["daily"]
    close, atr = daily["close"], daily["atr14"]
    return {
        "symbol": symbol,
        "action": "BUY",
        "entry": close,
        "stop": round(close - stop_atr * atr, 4),
        "target": round(close + 3 * stop_atr * atr, 4),
        "confidence": confidence,
        "horizon_sessions": 5,
        "reason": f"{symbol} in a steady uptrend with a shallow pullback.",
        "key_risks": ["market reversal"],
    }


def hold_for(symbol: str) -> dict[str, Any]:
    return {
        "symbol": symbol,
        "action": "HOLD",
        "entry": None,
        "stop": None,
        "target": None,
        "confidence": 0.2,
        "horizon_sessions": 5,
        "reason": "No edge.",
        "key_risks": [],
    }


class FakeClient:
    """Stands in for ClaudeClient: records the prompt, returns a canned result."""

    def __init__(self, respond):
        self.respond = respond
        self.calls: list[dict[str, Any]] = []

    def structured(self, *, system: str, user: str, schema: dict[str, Any]) -> LLMResult:
        self.calls.append({"system": system, "user": user, "schema": schema})
        return self.respond(snapshot_of(user))


def ok(data: dict[str, Any]) -> LLMResult:
    usage = LLMUsage(input_tokens=12_000, output_tokens=3_000)
    return LLMResult(
        status="ok",
        data=data,
        raw_text=json.dumps(data),
        model="claude-opus-5-5",
        stop_reason="end_turn",
        usage=usage,
        cost_usd=usage.cost_usd("claude-opus-5-5"),
    )


class Sink:
    def __init__(self):
        self.events: list[tuple[EventKind, str]] = []

    def emit(self, kind, title, body, **kw):
        self.events.append((kind, title))


def service(
    db,
    clock,
    calendar,
    client=None,
    *,
    key="test-claude-key",
    mode="paper",
    trading=None,
    events=None,
):
    made: list[str] = []

    def factory(api_key, params):
        made.append(api_key)
        if client is None:
            raise AssertionError("the API must not be called")
        return client

    svc = ClaudeTraderService(
        db,
        trading or loaded(),
        clock,
        calendar,
        mode=mode,
        api_key=key,
        events=events,
        client_factory=factory,
    )
    svc.made = made  # type: ignore[attr-defined]
    return svc


def signals_next_session(db, cache, calendar, svc, clock_at) -> dict[str, Any]:
    from backend.core.clock import FixedClock

    strategy = ClaudeTraderStrategy(svc.params.model_dump())
    strategy.bind(svc)
    svc.clock = FixedClock(clock_at)
    signals = SignalService(db, svc.trading, [strategy], FixedClock(clock_at), calendar, cache)
    run = signals.generate(as_of=clock_at, symbols=list(SYMBOLS))
    return {sig.symbol: sig for sig in run.signals}


# -- the Claude client ------------------------------------------------------------------------


class FakeStream:
    def __init__(self, message=None, exc=None):
        self.message, self.exc = message, exc

    def __enter__(self):
        if self.exc is not None:
            raise self.exc
        return self

    def __exit__(self, *a):
        return False

    def get_final_message(self):
        return self.message


class FakeSDK:
    def __init__(self, message=None, exc=None):
        self.kwargs: dict[str, Any] = {}
        sdk = self

        class Messages:
            def stream(self, **kwargs):
                sdk.kwargs = kwargs
                return FakeStream(message, exc)

        self.beta = SimpleNamespace(messages=Messages())


def message(text: str, stop_reason: str = "end_turn", model: str = "claude-opus-5-5"):
    return SimpleNamespace(
        content=[
            SimpleNamespace(type="thinking", thinking=""),
            SimpleNamespace(type="text", text=text),
        ],
        stop_reason=stop_reason,
        stop_details=SimpleNamespace(category="cyber") if stop_reason == "refusal" else None,
        model=model,
        usage=SimpleNamespace(
            input_tokens=10_000,
            output_tokens=2_000,
            cache_read_input_tokens=1_000,
            cache_creation_input_tokens=0,
        ),
    )


def test_client_sends_the_specified_request_and_parses_structured_output():
    sdk = FakeSDK(message(json.dumps({"market_view": "calm", "decisions": []})))
    result = ClaudeClient("k", sdk=sdk).structured(
        system="SYS", user="USER", schema=DECISION_SCHEMA
    )
    assert result.ok and result.data == {"market_view": "calm", "decisions": []}
    kw = sdk.kwargs
    assert kw["model"] == "claude-opus-5-5"
    assert kw["thinking"] == {"type": "adaptive"}
    assert kw["output_config"]["effort"] == "high"
    assert kw["output_config"]["format"] == {"type": "json_schema", "schema": DECISION_SCHEMA}
    assert kw["betas"] == ["server-side-fallback-2026-07-01"] and kw["fallbacks"] == "default"
    assert kw["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert kw["messages"] == [{"role": "user", "content": "USER"}]
    # $4/M input, $20/M output, $0.20/M cache reads.
    assert result.cost_usd == pytest.approx(0.04 + 0.04 + 0.0002)
    assert result.model == "claude-opus-5-5"


@pytest.mark.parametrize(
    ("msg", "exc", "status"),
    [
        (message("{}", stop_reason="refusal"), None, "refusal"),
        (message('{"decisions": [', stop_reason="max_tokens"), None, "max_tokens"),
        (message("not json at all"), None, "malformed"),
        (message("[1, 2]"), None, "malformed"),
        (
            None,
            anthropic.APITimeoutError(request=httpx2.Request("POST", "https://api.anthropic.com")),
            "timeout",
        ),
        (
            None,
            anthropic.APIConnectionError(
                request=httpx2.Request("POST", "https://api.anthropic.com")
            ),
            "api_error",
        ),
        (None, RuntimeError("anything else"), "api_error"),
    ],
)
def test_client_never_raises_and_checks_stop_reason_first(msg, exc, status):
    result = ClaudeClient("k", sdk=FakeSDK(msg, exc)).structured(
        system="S", user="U", schema=DECISION_SCHEMA
    )
    assert result.status == status and not result.ok and result.data is None
    if msg is not None:  # usage and cost are still recorded for billed responses
        assert result.usage.input_tokens == 10_000 and result.cost_usd > 0


def test_unknown_fallback_model_is_priced_conservatively():
    usage = LLMUsage(input_tokens=1_000_000)
    assert usage.cost_usd("some-future-model") >= usage.cost_usd("claude-opus-5-5")


# -- validation ------------------------------------------------------------------------------

FACTS = {
    "AAA": SymbolFacts(close=100.0, atr=2.0, sma20=99.0),
    "BBB": SymbolFacts(close=50.0, atr=1.0, sma20=49.0),
    "CCC": SymbolFacts(close=20.0, atr=0.5, sma20=19.8),
    "HELD": SymbolFacts(close=30.0, atr=1.0, sma20=29.0, held_by="claude_trader"),
    "OTHER": SymbolFacts(close=30.0, atr=1.0, sma20=29.0, held_by="momentum"),
    "HOT": SymbolFacts(close=110.0, atr=2.0, sma20=100.0),  # 5 ATR above SMA20
}


def d(symbol, action="BUY", entry=100.0, stop=96.0, target=110.0, confidence=0.6, **kw):
    return {
        "symbol": symbol,
        "action": action,
        "entry": entry,
        "stop": stop,
        "target": target,
        "confidence": confidence,
        "horizon_sessions": kw.pop("horizon_sessions", 5),
        "reason": kw.pop("reason", "because"),
        "key_risks": ["x"],
        **kw,
    }


def test_valid_decisions_are_accepted():
    out = validate_decisions(
        [
            d("AAA"),
            d("HELD", "SELL", None, None, None),
            d("BBB", "HOLD", None, None, None),
        ],
        FACTS,
        max_new_entries=2,
    )
    assert {x["symbol"]: x["action"] for x in out.accepted} == {
        "AAA": "BUY",
        "HELD": "SELL",
        "BBB": "HOLD",
    }
    assert out.dropped == []


@pytest.mark.parametrize(
    ("decision", "why"),
    [
        (d("ZZZ"), "not among the candidates"),
        (d("AAA", "SHORT"), "unknown action"),
        (d("AAA", "SELL", None, None, None), "no open position"),
        (d("OTHER", "SELL", None, None, None), "held by strategy momentum"),
        (d("HELD"), "already held"),
        (d("AAA", stop=101.0), "stop < entry < target"),
        (d("AAA", target=99.0), "stop < entry < target"),
        (d("AAA", entry=float("nan")), "finite entry"),
        (d("AAA", stop=None), "finite entry"),
        (d("AAA", stop=99.5), "stop distance 0.25 ATR"),
        (d("AAA", stop=90.0), "stop distance 5.00 ATR"),
        (d("AAA", entry=106.0, stop=102.0, target=115.0), "more than 2 ATR from the latest close"),
        (d("HOT", entry=110.0, stop=106.0, target=120.0), "do not chase"),
        (d("AAA", confidence=1.5), "confidence"),
        (d("AAA", confidence="high"), "confidence"),
        (d("AAA", horizon_sessions=0), "horizon_sessions"),
        (d("AAA", reason="  "), "missing reason"),
        ("not an object", "not an object"),
    ],
)
def test_invalid_decisions_are_dropped_with_a_reason(decision, why):
    out = validate_decisions([decision], FACTS, max_new_entries=2)
    assert not out.accepted
    assert len(out.dropped) == 1 and why in out.dropped[0]["why"]


def test_extra_buys_beyond_the_daily_cap_are_dropped_lowest_confidence_first():
    out = validate_decisions(
        [
            d("AAA", confidence=0.5),
            d("BBB", entry=50.0, stop=48.0, target=55.0, confidence=0.9),
            d("CCC", entry=20.0, stop=19.0, target=23.0, confidence=0.7),
        ],
        FACTS,
        max_new_entries=2,
    )
    assert [x["symbol"] for x in out.accepted] == ["BBB", "CCC"]
    assert out.dropped[0]["symbol"] == "AAA" and "max_new_entries_per_day" in out.dropped[0]["why"]


def test_duplicates_and_non_lists_never_raise():
    out = validate_decisions([d("AAA"), d("aaa")], FACTS, max_new_entries=2)
    assert len(out.accepted) == 1 and "duplicate" in out.dropped[0]["why"]
    assert validate_decisions({"oops": 1}, FACTS, max_new_entries=2).dropped


# -- the decision step and the strategy --------------------------------------------------------


def test_valid_decisions_become_uncalibrated_signals_for_the_next_session(
    db, clock, calendar, cache
):
    seed_market(db, clock, calendar)
    client = FakeClient(
        lambda snap: ok(
            {"market_view": "steady", "decisions": [buy_for(snap, "AAPL"), hold_for("MSFT")]}
        )
    )
    svc = service(db, clock, calendar, client)
    summary = svc.run(as_of=clock.now())
    assert summary["status"] == "ok" and summary["actionable"] == 1, summary
    assert summary["for_session"] == NEXT.isoformat()
    sent = client.calls[0]
    assert set(snapshot_of(sent["user"])["candidates"]) == set(SYMBOLS)
    assert "PAPER" in sent["system"] and "HOLD is always an acceptable answer" in sent["system"]
    with db.session() as s:
        row = s.scalar(select(ClaudeTraderCall))
        assert row.status == "ok" and row.api_called and row.model_used == "claude-opus-5-5"
        assert row.input_tokens == 12_000 and row.cost_usd == pytest.approx(0.108)
        assert row.prompt_sha256 and row.context["candidates"] and row.raw_response
        assert row.for_session == NEXT and row.session_date == LAST

    sigs = signals_next_session(db, cache, calendar, svc, CYCLE)
    buy, hold = sigs["AAPL"], sigs["MSFT"]
    assert buy.action is SignalAction.BUY and buy.strategy == "claude_trader"
    assert buy.confidence_kind is ConfidenceKind.UNCALIBRATED and buy.confidence == 0.7
    assert buy.stop < buy.entry < buy.target
    assert buy.indicators["claude_call_id"] == summary["call_id"]
    assert buy.suggested_position_pct is None  # sizing is the risk engine's job
    assert hold.action is SignalAction.HOLD and "Claude: HOLD" in hold.reason
    # A rerun of the market-analysis job does not call the API again.
    assert svc.run(as_of=clock.now())["status"] == "already_decided"
    assert len(client.calls) == 1


def test_invalid_decisions_are_stored_as_drops_and_yield_hold(db, clock, calendar, cache):
    seed_market(db, clock, calendar)

    def respond(snap):
        bad = buy_for(snap, "AAPL", stop_atr=6.0)  # stop too far
        return ok({"market_view": "x", "decisions": [bad, {**hold_for("TSLA")}]})

    svc = service(db, clock, calendar, FakeClient(respond))
    summary = svc.run(as_of=clock.now())
    assert summary["status"] == "ok" and summary["actionable"] == 0 and summary["dropped"] == 2
    with db.session() as s:
        dropped = s.scalar(select(ClaudeTraderCall)).dropped
    whys = " | ".join(x["why"] for x in dropped)
    assert "stop distance" in whys and "not among the candidates" in whys
    sigs = signals_next_session(db, cache, calendar, svc, CYCLE)
    assert all(sig.action is SignalAction.HOLD for sig in sigs.values())


@pytest.mark.parametrize(
    ("result", "status"),
    [
        (LLMResult(status="refusal", stop_reason="refusal", error="refused"), "refusal"),
        (LLMResult(status="timeout", error="APITimeoutError"), "timeout"),
        (LLMResult(status="malformed", raw_text="{oops", error="invalid JSON"), "malformed"),
        (LLMResult(status="max_tokens", stop_reason="max_tokens"), "max_tokens"),
        (LLMResult(status="api_error", error="500"), "api_error"),
    ],
)
def test_api_failures_mean_hold_and_an_event(db, clock, calendar, cache, result, status):
    seed_market(db, clock, calendar)
    sink = Sink()
    svc = service(db, clock, calendar, FakeClient(lambda snap: result), events=sink)
    summary = svc.run(as_of=clock.now())
    assert summary["status"] == status and summary["decisions"] == 0
    assert any(kind is EventKind.PROVIDER_FAILURE for kind, _ in sink.events)
    assert svc.plan_for(NEXT) is None
    sigs = signals_next_session(db, cache, calendar, svc, CYCLE)
    assert sigs and all(sig.action is SignalAction.HOLD for sig in sigs.values())
    assert all("no Claude decisions" in sig.reason for sig in sigs.values())


def test_missing_key_means_hold_without_calling_the_api(db, clock, calendar, cache):
    seed_market(db, clock, calendar)
    svc = service(db, clock, calendar, None, key=None)
    summary = svc.run(as_of=clock.now())
    assert summary["status"] == "no_api_key" and summary["reason"] == NO_KEY
    assert svc.made == [] and not summary["api_called"]
    assert svc.summary()["key_configured"] is False


def test_budget_exhausted_stops_calls_for_the_month(db, clock, calendar):
    seed_market(db, clock, calendar)
    with db.session() as s:
        s.add(
            ClaudeTraderCall(
                created_at=clock.now() - timedelta(days=3),
                as_of=clock.now() - timedelta(days=3),
                session_date=date(2024, 7, 5),
                for_session=date(2024, 7, 8),
                mode="paper",
                status="ok",
                api_called=True,
                model_requested="claude-opus-5-5",
                effort="high",
                prompt_version="1",
                cost_usd=24.99,
                config_sha256="t" * 64,
                actor="test",
            )
        )
    sink = Sink()
    svc = service(db, clock, calendar, None, trading=loaded(monthly_budget_usd=10), events=sink)
    summary = svc.run(as_of=clock.now())
    assert summary["status"] == "budget_exhausted" and svc.made == []
    assert any("budget" in title for _, title in sink.events)
    panel = svc.summary()["cost"]
    assert panel["budget_exhausted"] and panel["month_to_date_usd"] == pytest.approx(24.99)


def test_daily_call_limit(db, clock, calendar):
    seed_market(db, clock, calendar)
    responses = iter([LLMResult(status="timeout"), LLMResult(status="timeout")])
    svc = service(
        db,
        clock,
        calendar,
        FakeClient(lambda snap: next(responses)),
        trading=loaded(max_calls_per_day=2),
    )
    assert [svc.run(as_of=clock.now())["status"] for _ in range(3)] == [
        "timeout",
        "timeout",
        "call_limit",
    ]


def test_disabled_strategy_does_nothing(db, clock, calendar):
    svc = service(db, clock, calendar, None, trading=loaded(enabled=False))
    assert svc.run(as_of=clock.now()) == {"status": "disabled"}
    with db.session() as s:
        assert s.scalar(select(ClaudeTraderCall)) is None


def test_an_unexpected_failure_never_reaches_the_worker(db, clock, calendar, monkeypatch):
    seed_market(db, clock, calendar)
    monkeypatch.setattr(ContextBuilder, "build", lambda *a, **k: 1 / 0)
    sink = Sink()
    out = service(db, clock, calendar, None, events=sink).run(as_of=clock.now())
    assert out["status"] == "error" and "ZeroDivisionError" in out["error"]
    assert sink.events and sink.events[0][0] is EventKind.JOB_FAILURE


# -- paper only --------------------------------------------------------------------------------


def test_live_mode_refuses_without_an_api_call(db, clock, calendar):
    seed_market(db, clock, calendar)
    sink = Sink()
    svc = service(db, clock, calendar, None, mode="live", events=sink)
    summary = svc.run(as_of=clock.now())
    assert summary["status"] == "refused_live" and svc.made == []
    assert sink.events and "not paper" in sink.events[0][1]


class LiveSource:
    """A decision source that holds valid BUY and SELL decisions but reports live mode."""

    mode = "live"

    def plan_for(self, session):
        decisions = {
            s: {
                "symbol": s,
                "action": "BUY" if s == "AAPL" else "SELL",
                "stop": 1.0,
                "target": 1000.0,
                "confidence": 0.9,
                "horizon_sessions": 5,
                "reason": "would trade",
            }
            for s in SYMBOLS
        }
        return StoredPlan(call_id=1, for_session=session, decisions=decisions)


def test_live_mode_emits_no_buy_or_sell(db, clock, calendar, cache):
    seed_market(db, clock, calendar)
    from backend.core.clock import FixedClock

    strategy = ClaudeTraderStrategy()
    strategy.bind(LiveSource())
    signals = SignalService(db, loaded(), [strategy], FixedClock(CYCLE), calendar, cache)
    run = signals.generate(as_of=CYCLE, symbols=list(SYMBOLS))
    assert run.signals and all(sig.action is SignalAction.HOLD for sig in run.signals)
    assert all(sig.reason == NOT_PAPER for sig in run.signals)
    # The same stored plan in paper mode would trade, so the refusal is what stops it.
    paper = LiveSource()
    paper.mode = "paper"
    strategy.bind(paper)
    later = CYCLE + timedelta(minutes=5)
    signals = SignalService(db, loaded(), [strategy], FixedClock(later), calendar, cache)
    run = signals.generate(as_of=later, symbols=list(SYMBOLS))
    assert any(sig.is_actionable for sig in run.signals)


def test_without_a_source_backtests_get_hold(calendar):
    from backend.core.config import load_trading_config as load
    from backend.strategies.context import MarketContext, SizingLimits

    first = start_for(calendar, LAST, 80)
    frame = frame_from_closes(closes(), calendar, start=first)
    ctx = MarketContext(
        as_of=CYCLE,
        timeframe=load(DEFAULT_TRADING_CONFIG).config.data.default_timeframe,
        frames={"AAPL": frame},
        symbols=["AAPL"],
        calendar=calendar,
        sizing=SizingLimits(0.005, 0.1),
    )
    out = ClaudeTraderStrategy().run(ctx)
    assert (
        out.signals[0].action is SignalAction.HOLD and "never call Claude" in out.signals[0].reason
    )


# -- point in time -----------------------------------------------------------------------------


def test_context_contains_nothing_after_as_of(db, clock, calendar):
    seed_market(db, clock, calendar)
    as_of = clock.now()
    later = as_of + timedelta(hours=20)
    # A bar for the next session, available only at its close.
    store_frame(
        db,
        "AAPL",
        frame_from_closes([999.0], calendar, start=NEXT),
        later,
    )
    with db.session() as s:
        for headline, available in (
            ("Old headline beats estimates", as_of - timedelta(hours=2)),
            ("FUTURE headline plunges", later),
        ):
            article = NewsArticle(
                provider="test",
                provider_id=headline,
                headline=headline,
                summary=None,
                symbols=["AAPL"],
                published_at=available - timedelta(minutes=5),
                available_at=available,
                ingested_at=available,
            )
            s.add(article)
            s.flush()
            s.add(NewsArticleSymbol(article_id=article.id, symbol="AAPL"))
        for ts, equity in ((as_of - timedelta(hours=1), 100_000.0), (later, 1.0)):
            s.add(
                AccountSnapshot(
                    ts=ts,
                    session_date=calendar.local_date(ts),
                    mode="paper",
                    source="test",
                    equity=equity,
                    cash=equity,
                    buying_power=equity,
                    recorded_by="test",
                    recorded_at=ts,
                )
            )
        for session, ts, label in (
            (LAST, as_of - timedelta(hours=1), "neutral"),
            (NEXT, later, "strong_bearish"),
        ):
            s.add(
                MarketRegimeRecord(
                    session_date=session,
                    as_of=ts,
                    regime=label,
                    config_sha256="t" * 64,
                    created_at=ts,
                )
            )
        # A scan made after the decision time is ignored.
        future_run = ScannerRun(
            as_of=later,
            session_date=NEXT,
            status="succeeded",
            triggered_by="test",
            config_sha256="t" * 64,
            created_at=later,
        )
        s.add(future_run)
        s.flush()
        s.add(
            ScannerCandidate(
                run_id=future_run.id,
                rank=1,
                symbol="NVDA",
                price=1,
                bar_ts=later,
                strategy="momentum",
                score=99,
                entry=1,
                stop=0.5,
                target=2,
                risk_reward=2,
                holding_sessions=5,
                reason="future",
            )
        )
    with db.session() as s:
        built = ContextBuilder(
            s, loaded().config, calendar, mode="paper", strategy_name="claude_trader"
        ).build(as_of, 20)
    payload = built.payload
    text = json.dumps(payload, default=str)
    assert set(payload["candidates"]) == set(SYMBOLS)  # NVDA's future scan is invisible
    assert payload["candidates"]["AAPL"]["daily"]["last_bar"] == "2024-07-10"
    assert "999" not in text and "FUTURE" not in text and "strong_bearish" not in text
    assert payload["account"]["equity"] == 100_000.0
    assert payload["regime"]["label"] == "neutral"
    assert [n["headline"] for n in payload["candidates"]["AAPL"]["news"]] == [
        "Old headline beats estimates"
    ]
    assert payload["candidates"]["AAPL"]["news"][0]["sentiment"] in {
        "positive",
        "neutral",
        "negative",
    }
    assert payload["decide_for_session"] == NEXT.isoformat()
    # Chart arrays and other bulky fields are not sent.
    assert "chart" not in text
    # Every bar-derived number is consistent with data available at as_of.
    for symbol in SYMBOLS:
        assert built.facts[symbol].close == payload["candidates"][symbol]["daily"]["close"]


# -- configuration and credentials -------------------------------------------------------------


def test_default_config_ships_disabled_with_documented_params():
    entry = load_trading_config(DEFAULT_TRADING_CONFIG).config.strategies["claude_trader"]
    assert entry.enabled is False
    assert entry.params == {
        "model": "claude-opus-5-5",
        "effort": "high",
        "max_candidates": 20,
        "max_new_entries_per_day": 2,
        "max_calls_per_day": 3,
        "monthly_budget_usd": 25,
    }


@pytest.mark.parametrize(
    "params",
    [
        {"surprise": 1},
        {"max_new_entries_per_day": 50},
        {"monthly_budget_usd": 0},
        {"effort": "huge"},
    ],
)
def test_invalid_params_stop_the_process(params):
    with pytest.raises(ConfigurationError):
        build_strategies({"claude_trader": StrategyEntry(enabled=True, params=params)})


def test_saved_key_takes_precedence_over_the_environment():
    from backend.core.config import Settings

    defaults = Settings(
        _env_file=None, trading_mode=TradingMode.PAPER, anthropic_api_key="env-key-123"
    )
    assert defaults.anthropic_api_key.get_secret_value() == "env-key-123"
    snapshot = CredentialSnapshot(
        (("llm.anthropic", 1),),
        (SavedCredential("llm.anthropic", 1, {"api_key": "vault-key-456"}),),
    )
    settings = saved_paper_settings(defaults, snapshot)
    assert settings.anthropic_api_key.get_secret_value() == "vault-key-456"
    cleared = saved_paper_settings(defaults, CredentialSnapshot((("llm.anthropic", 2),), ()))
    assert cleared.anthropic_api_key.get_secret_value() == "env-key-123"


def test_claude_trader_cannot_be_backtested(db, clock, calendar):
    from backend.backtesting.service import BacktestService

    with pytest.raises(ValueError, match="cannot be backtested"):
        BacktestService(db, loaded(), clock, calendar).build_strategy("claude_trader")
