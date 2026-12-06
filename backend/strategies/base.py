"""Signal model and strategy interface.

A strategy turns a point-in-time ``MarketContext`` into one ``Signal`` per
evaluated symbol: BUY or SELL with entry, stop-loss, target, a heuristic
confidence and a human-readable reason, or HOLD with the reason nothing was
proposed. Signals are proposals only: the risk engine decides what, if
anything, is traded and at what size.
"""

from __future__ import annotations

import hashlib
import json
import math
from abc import ABC, abstractmethod
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, ClassVar

import pandas as pd
from pydantic import BaseModel, ConfigDict, Field

from backend.core.enums import ConfidenceKind, SignalAction, Timeframe
from backend.core.logging import get_logger
from backend.core.sizing import risk_based_position_pct
from backend.strategies import indicators as ind
from backend.strategies.context import WARMUP_BARS, MarketContext

log = get_logger(__name__)


def _finite_positive(value: float | None) -> bool:
    return value is not None and math.isfinite(value) and value > 0


@dataclass(frozen=True, slots=True)
class Signal:
    symbol: str
    strategy: str
    strategy_version: str
    params_hash: str
    timeframe: Timeframe
    as_of: datetime
    bar_ts: datetime
    action: SignalAction
    reason: str
    confidence: float = 0.0
    confidence_kind: ConfidenceKind = ConfidenceKind.UNCALIBRATED
    entry: float | None = None
    stop: float | None = None
    target: float | None = None
    suggested_position_pct: float | None = None
    indicators: Mapping[str, float | None] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.reason or not self.reason.strip():
            raise ValueError("a signal needs a reason")
        if self.as_of.tzinfo is None or self.bar_ts.tzinfo is None:
            raise ValueError("signal timestamps must be timezone-aware")
        if self.bar_ts > self.as_of:
            raise ValueError("a signal cannot use a bar later than its decision time")
        if not (math.isfinite(self.confidence) and 0.0 <= self.confidence <= 1.0):
            raise ValueError("confidence must be within [0, 1]")
        for key, value in self.indicators.items():
            if value is not None and not math.isfinite(value):
                raise ValueError(f"indicator {key} is not finite; use None for missing values")
        prices = (self.entry, self.stop, self.target)
        if self.action is SignalAction.HOLD:
            if any(p is not None for p in (*prices, self.suggested_position_pct)):
                raise ValueError("a HOLD signal carries no prices or size")
            return
        if not all(_finite_positive(p) for p in prices):
            raise ValueError(f"a {self.action.value} signal needs positive entry, stop and target")
        entry, stop, target = prices
        assert entry is not None and stop is not None and target is not None
        if self.action is SignalAction.BUY and not stop < entry < target:
            raise ValueError("BUY requires stop < entry < target")
        if self.action is SignalAction.SELL and not target < entry < stop:
            raise ValueError("SELL requires target < entry < stop")
        pct = self.suggested_position_pct
        if pct is not None and not (math.isfinite(pct) and 0 < pct <= 1):
            raise ValueError("suggested_position_pct must be within (0, 1]")

    @property
    def is_actionable(self) -> bool:
        return self.action is not SignalAction.HOLD

    @property
    def risk_per_share(self) -> float | None:
        if self.entry is None or self.stop is None:
            return None
        return abs(self.entry - self.stop)

    @property
    def risk_reward(self) -> float | None:
        if self.entry is None or self.stop is None or self.target is None:
            return None
        return abs(self.target - self.entry) / abs(self.entry - self.stop)

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "strategy": self.strategy,
            "strategy_version": self.strategy_version,
            "params_hash": self.params_hash,
            "timeframe": self.timeframe.value,
            "as_of": self.as_of.isoformat(),
            "bar_ts": self.bar_ts.isoformat(),
            "action": self.action.value,
            "reason": self.reason,
            "confidence": self.confidence,
            "confidence_kind": self.confidence_kind.value,
            "entry": self.entry,
            "stop": self.stop,
            "target": self.target,
            "risk_reward": self.risk_reward,
            "suggested_position_pct": self.suggested_position_pct,
            "indicators": dict(self.indicators),
        }


class StrategyParams(BaseModel):
    """Base for strategy parameters: immutable, unknown keys rejected."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    atr_period: int = Field(default=14, ge=2, le=100)
    stop_atr: float = Field(default=2.0, ge=0.5, le=10.0)


class FixedTargetParams(StrategyParams):
    """Target = entry +/- ``reward_risk`` x stop distance."""

    reward_risk: float = Field(default=2.0, ge=1.0, le=10.0)


def check_fast_slow(model: Any) -> Any:
    if model.fast >= model.slow:
        raise ValueError("fast must be shorter than slow")
    return model


@dataclass(frozen=True)
class Check:
    """One condition of a setup, phrased with its value and requirement."""

    text: str
    passed: bool


def decide(long: list[Check], short: list[Check]) -> tuple[SignalAction, str]:
    """BUY if every long check passes, SELL if every short check passes, else HOLD."""
    if long and all(c.passed for c in long):
        return SignalAction.BUY, "; ".join(c.text for c in long)
    if short and all(c.passed for c in short):
        return SignalAction.SELL, "; ".join(c.text for c in short)
    unmet_long = "; ".join(c.text for c in long if not c.passed) or "n/a"
    unmet_short = "; ".join(c.text for c in short if not c.passed) or "n/a"
    reason = f"no setup. Unmet for long: {unmet_long}. Unmet for short: {unmet_short}."
    return SignalAction.HOLD, reason


@dataclass
class StrategyOutput:
    signals: list[Signal] = field(default_factory=list)
    errors: dict[str, str] = field(default_factory=dict)  # symbol -> error


def clean(values: Mapping[str, Any]) -> dict[str, float | None]:
    """Indicator snapshot for a signal: floats, with NaN/None as None."""
    out: dict[str, float | None] = {}
    for key, value in values.items():
        if value is None:
            out[key] = None
            continue
        f = float(value)
        out[key] = f if math.isfinite(f) else None
    return out


def fmt(value: float | None, digits: int = 2) -> str:
    return "n/a" if value is None or not math.isfinite(value) else f"{value:,.{digits}f}"


def pct(value: float | None, digits: int = 1) -> str:
    return "n/a" if value is None or not math.isfinite(value) else f"{value * 100:+.{digits}f}%"


def last(series: pd.Series) -> float | None:
    if len(series) == 0:
        return None
    value = series.iloc[-1]
    if value is None or pd.isna(value):
        return None
    return float(value)


class Strategy(ABC):
    name: ClassVar[str]
    version: ClassVar[str]
    description: ClassVar[str]
    Params: ClassVar[type[StrategyParams]] = StrategyParams
    supported_timeframes: ClassVar[tuple[Timeframe, ...]] = (Timeframe.DAY_1,)

    def __init__(self, params: StrategyParams | Mapping[str, Any] | None = None):
        if isinstance(params, self.Params):
            self.params = params
        else:
            self.params = self.Params.model_validate(dict(params or {}))
        canonical = json.dumps(
            {
                "strategy": self.name,
                "version": self.version,
                "params": self.params.model_dump(mode="json"),
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        self.params_hash = hashlib.sha256(canonical.encode()).hexdigest()

    @property
    @abstractmethod
    def required_bars(self) -> int:
        """Bars needed before every indicator the strategy uses is out of warm-up."""

    @property
    def lookback_bars(self) -> int:
        """Bars handed to the strategy at each decision: its minimum plus warm-up.

        Live signal generation and backtests both use this window, so a signal
        depends only on the strategy, its parameters and the data.
        """
        return self.required_bars + WARMUP_BARS

    def run(self, context: MarketContext) -> StrategyOutput:
        """Evaluate every symbol; an error on one symbol does not stop the others."""
        out = StrategyOutput()
        if context.timeframe not in self.supported_timeframes:
            for symbol in context.symbols:
                out.errors[symbol] = f"{self.name} does not support {context.timeframe.value}"
            return out
        for symbol in context.symbols:
            try:
                out.signals.append(self.evaluate_symbol(context, symbol))
            except Exception as exc:
                log.exception("strategy evaluation failed", extra={"strategy": self.name})
                out.errors[symbol] = f"{type(exc).__name__}: {exc}"
        return out

    def evaluate_symbol(self, context: MarketContext, symbol: str) -> Signal:
        bars = context.bars(symbol)
        gate = self.data_gate(context, symbol, bars)
        if gate is not None:
            return gate
        return self.evaluate(symbol, bars, context)

    def data_gate(self, context: MarketContext, symbol: str, bars: pd.DataFrame) -> Signal | None:
        """HOLD when history is too short or the latest bar is stale."""
        if len(bars) == 0:
            return self.hold(symbol, context, None, "no bars available at the decision time")
        if len(bars) < self.required_bars:
            return self.hold(
                symbol,
                context,
                bars,
                f"insufficient history: {len(bars)} bars, need {self.required_bars}",
            )
        fresh = context.freshness(symbol)
        if fresh.is_stale:
            return self.hold(symbol, context, bars, f"stale data: {fresh.reason}")
        return None

    @abstractmethod
    def evaluate(self, symbol: str, bars: pd.DataFrame, context: MarketContext) -> Signal:
        """Produce the signal for one symbol from bars that passed the data gate."""

    # -- signal builders -------------------------------------------------------------

    def _bar_ts(self, context: MarketContext, bars: pd.DataFrame | None) -> datetime:
        if bars is None or len(bars) == 0:
            return context.as_of
        return bars.index[-1].to_pydatetime()

    def hold(
        self,
        symbol: str,
        context: MarketContext,
        bars: pd.DataFrame | None,
        reason: str,
        indicators: Mapping[str, Any] | None = None,
    ) -> Signal:
        return Signal(
            symbol=symbol,
            strategy=self.name,
            strategy_version=self.version,
            params_hash=self.params_hash,
            timeframe=context.timeframe,
            as_of=context.as_of,
            bar_ts=self._bar_ts(context, bars),
            action=SignalAction.HOLD,
            reason=reason,
            indicators=clean(indicators or {}),
        )

    def entry_signal(
        self,
        symbol: str,
        context: MarketContext,
        bars: pd.DataFrame,
        action: SignalAction,
        *,
        atr: float,
        confidence: float,
        reason: str,
        indicators: Mapping[str, Any],
        target: float | None = None,
        min_reward_risk: float | None = None,
    ) -> Signal:
        """BUY/SELL at the last close with an ATR stop; HOLD if levels are unusable.

        The target defaults to ``reward_risk`` times the stop distance. A strategy
        may pass its own target (e.g. a moving average); the signal then needs at
        least ``min_reward_risk``.
        """
        entry = float(bars["close"].iloc[-1])
        snapshot = {**indicators, "atr": atr}
        if not (math.isfinite(atr) and atr > 0):
            return self.hold(symbol, context, bars, "ATR unavailable or zero", snapshot)
        distance = self.params.stop_atr * atr
        sign = 1.0 if action is SignalAction.BUY else -1.0
        stop = entry - sign * distance
        if target is None:
            reward_risk = getattr(self.params, "reward_risk", None)
            if reward_risk is None:
                raise TypeError(f"{self.name} must pass a target (no reward_risk parameter)")
            target = entry + sign * reward_risk * distance
        if stop <= 0 or target <= 0:
            return self.hold(
                symbol,
                context,
                bars,
                f"{action.value} setup rejected: stop {fmt(stop)} / target {fmt(target)} "
                "not a positive price",
                snapshot,
            )
        if sign * (target - entry) <= 0:
            return self.hold(
                symbol, context, bars, f"{action.value} setup rejected: no room to target", snapshot
            )
        rr = abs(target - entry) / distance
        if min_reward_risk is not None and rr < min_reward_risk:
            return self.hold(
                symbol,
                context,
                bars,
                f"{action.value} setup rejected: reward/risk {rr:.2f} below {min_reward_risk:.2f}",
                snapshot,
            )
        size = risk_based_position_pct(
            entry, stop, context.sizing.risk_per_trade_pct, context.sizing.max_position_pct
        )
        levels = (
            f" Entry {fmt(entry)}, stop {fmt(stop)} ({self.params.stop_atr:g} ATR), "
            f"target {fmt(target)} (reward/risk {rr:.2f})."
        )
        return Signal(
            symbol=symbol,
            strategy=self.name,
            strategy_version=self.version,
            params_hash=self.params_hash,
            timeframe=context.timeframe,
            as_of=context.as_of,
            bar_ts=self._bar_ts(context, bars),
            action=action,
            reason=reason + levels,
            confidence=min(1.0, max(0.0, float(confidence))),
            entry=entry,
            stop=stop,
            target=target,
            suggested_position_pct=size,
            indicators=clean(snapshot),
        )

    def atr(self, bars: pd.DataFrame) -> float:
        value = last(ind.atr(bars["high"], bars["low"], bars["close"], self.params.atr_period))
        return value if value is not None else math.nan

    def signal_from(
        self,
        symbol: str,
        context: MarketContext,
        bars: pd.DataFrame,
        long: list[Check],
        short: list[Check],
        *,
        atr: float,
        confidence: float,
        indicators: Mapping[str, Any],
        target: float | None = None,
        min_reward_risk: float | None = None,
    ) -> Signal:
        action, why = decide(long, short)
        if action is SignalAction.HOLD:
            return self.hold(symbol, context, bars, why, {**indicators, "atr": atr})
        return self.entry_signal(
            symbol,
            context,
            bars,
            action,
            atr=atr,
            confidence=confidence,
            reason=f"{action.value.upper()} ({self.name}): {why}.",
            indicators=indicators,
            target=target,
            min_reward_risk=min_reward_risk,
        )

    def describe(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "version": self.version,
            "description": self.description,
            "params": self.params.model_dump(mode="json"),
            "params_hash": self.params_hash,
            "required_bars": self.required_bars,
            "lookback_bars": self.lookback_bars,
            "timeframes": [t.value for t in self.supported_timeframes],
        }
