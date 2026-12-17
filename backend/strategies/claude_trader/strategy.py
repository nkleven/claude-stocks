"""The ``claude_trader`` strategy: stored Claude decisions become standard signals.

It never calls the API itself. Decisions are made once per session after the
close (``ClaudeTraderService.run``, from the worker's market-analysis job) and
stored; during the next session's trading cycles this strategy reads them and,
after re-checking them against the latest completed bars, emits BUY, SELL or
HOLD signals with confidence kind ``UNCALIBRATED``. The risk engine sizes and
approves every order exactly as for any other strategy.

Without a decision source (backtests, replays, tooling) or outside paper mode,
every symbol is HOLD with the reason.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date
from typing import Any, ClassVar, Literal, Protocol

import pandas as pd
from pydantic import Field

from backend.core.enums import ConfidenceKind, SignalAction
from backend.strategies import indicators as ind
from backend.strategies.base import (
    Signal,
    Strategy,
    StrategyOutput,
    StrategyParams,
    clean,
    fmt,
    last,
)
from backend.strategies.claude_trader.validation import (
    MAX_EXTENSION_ATR,
    SymbolFacts,
    extension_atr,
)
from backend.strategies.context import MarketContext

NAME = "claude_trader"
NOT_PAPER = "claude_trader runs on paper only; refused outside paper mode"


class ClaudeTraderParams(StrategyParams):
    """Validated like every strategy's parameters; unknown keys are rejected."""

    model: Literal["claude-opus-5-5", "claude-opus-5", "claude-sonnet-5-5", "claude-fable-5-2"] = (
        "claude-opus-5-5"
    )
    effort: Literal["low", "medium", "high", "xhigh", "max"] = "high"
    max_candidates: int = Field(default=20, ge=1, le=50)
    max_new_entries_per_day: int = Field(default=2, ge=0, le=5)
    max_calls_per_day: int = Field(default=3, ge=1, le=10)
    monthly_budget_usd: float = Field(default=25.0, gt=0, le=1000)


@dataclass(frozen=True)
class StoredPlan:
    call_id: int
    for_session: date
    decisions: dict[str, dict[str, Any]]


class DecisionSource(Protocol):
    @property
    def mode(self) -> str: ...

    def plan_for(self, session: date) -> StoredPlan | None: ...


class ClaudeTraderStrategy(Strategy):
    name: ClassVar[str] = NAME
    version: ClassVar[str] = "1"
    description: ClassVar[str] = (
        "Paper only: the Claude API proposes BUY/SELL/HOLD once per session from a "
        "point-in-time snapshot; the risk engine still sizes and approves every order."
    )
    Params = ClaudeTraderParams
    params: ClaudeTraderParams

    def __init__(self, params: Any = None):
        super().__init__(params)
        self.source: DecisionSource | None = None
        self._plan: StoredPlan | None = None
        self._plan_error: str | None = None

    def bind(self, source: DecisionSource | None) -> None:
        """Attach the read side of the stored decisions (done by the app container)."""
        self.source = source

    @property
    def required_bars(self) -> int:
        return max(21, self.params.atr_period + 1)

    def run(self, context: MarketContext) -> StrategyOutput:
        self._plan, self._plan_error = None, None
        if self.source is not None and self.source.mode == "paper":
            session = context.calendar.local_date(context.as_of)
            try:
                self._plan = self.source.plan_for(session)
            except Exception as exc:  # a read failure means HOLD, never a crash
                self._plan_error = f"stored decisions unavailable ({type(exc).__name__})"
        try:
            return super().run(context)
        finally:
            self._plan = None

    def evaluate(self, symbol: str, bars: pd.DataFrame, context: MarketContext) -> Signal:
        if self.source is None:
            return self.hold(
                symbol,
                context,
                bars,
                "no Claude decision source here (backtests and replays never call Claude)",
            )
        if self.source.mode != "paper":
            return self.hold(symbol, context, bars, NOT_PAPER)
        if self._plan_error:
            return self.hold(symbol, context, bars, self._plan_error)
        plan = self._plan
        if plan is None:
            return self.hold(symbol, context, bars, "no Claude decisions for this session")
        decision = plan.decisions.get(symbol)
        if decision is None:
            return self.hold(symbol, context, bars, "Claude made no decision for this symbol")
        close = float(bars["close"].iloc[-1])
        atr = self.atr(bars)
        sma20 = last(ind.sma(bars["close"].astype(float), 20))
        snap = {
            "claude_call_id": float(plan.call_id),
            "claude_confidence": float(decision.get("confidence") or 0.0),
            "horizon_sessions": float(decision.get("horizon_sessions") or 0),
            "close": close,
            "atr": atr,
            "sma_20": sma20,
        }
        why = str(decision.get("reason") or "").strip()
        action = decision.get("action")
        if action == "HOLD":
            return self.hold(symbol, context, bars, f"Claude: HOLD. {why}", snap)
        if not (math.isfinite(atr) and atr > 0):
            return self.hold(
                symbol, context, bars, "ATR unavailable; Claude decision not used", snap
            )
        if action == "SELL":
            # Exit through the existing exit path; levels are nominal (one ATR each way).
            return self._signal(
                symbol,
                context,
                bars,
                SignalAction.SELL,
                entry=close,
                stop=close + atr,
                target=max(close - atr, close * 0.5),
                confidence=float(decision["confidence"]),
                reason=f"SELL (claude_trader): {why}",
                indicators=snap,
            )
        stop, target = float(decision["stop"]), float(decision["target"])
        if not stop < close < target:
            return self.hold(
                symbol,
                context,
                bars,
                f"Claude BUY not used: latest close {fmt(close)} is outside stop {fmt(stop)} "
                f"/ target {fmt(target)}",
                snap,
            )
        ext = extension_atr(SymbolFacts(close=close, atr=atr, sma20=sma20))
        if ext is not None and ext > MAX_EXTENSION_ATR:
            return self.hold(
                symbol,
                context,
                bars,
                f"Claude BUY not used: close is {ext:.2f} ATR above its 20-day average "
                "(do not chase)",
                snap,
            )
        return self._signal(
            symbol,
            context,
            bars,
            SignalAction.BUY,
            entry=close,
            stop=stop,
            target=target,
            confidence=float(decision["confidence"]),
            reason=(
                f"BUY (claude_trader): {why} Entry {fmt(close)}, stop {fmt(stop)}, "
                f"target {fmt(target)}."
            ),
            indicators=snap,
        )

    def _signal(
        self,
        symbol: str,
        context: MarketContext,
        bars: pd.DataFrame,
        action: SignalAction,
        *,
        entry: float,
        stop: float,
        target: float,
        confidence: float,
        reason: str,
        indicators: dict[str, Any],
    ) -> Signal:
        return Signal(
            symbol=symbol,
            strategy=self.name,
            strategy_version=self.version,
            params_hash=self.params_hash,
            timeframe=context.timeframe,
            as_of=context.as_of,
            bar_ts=self._bar_ts(context, bars),
            action=action,
            reason=reason,
            confidence=min(1.0, max(0.0, confidence)),
            confidence_kind=ConfidenceKind.UNCALIBRATED,
            entry=entry,
            stop=stop,
            target=target,
            indicators=clean(indicators),
        )
