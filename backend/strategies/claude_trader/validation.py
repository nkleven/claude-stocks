"""Checks every decision Claude returns before it can become a signal.

Pure functions: no I/O. A decision that fails any check is dropped with the
reason, never repaired. Nothing in here raises on bad model output.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

MIN_STOP_ATR = 0.5
MAX_STOP_ATR = 4.0
MAX_EXTENSION_ATR = 2.0  # do not chase: close more than this many ATR above its SMA20
MAX_REASON_CHARS = 400
MAX_HORIZON_SESSIONS = 60
ACTIONS = ("BUY", "SELL", "HOLD")


@dataclass(frozen=True)
class SymbolFacts:
    """What validation needs to know about one symbol at the decision time."""

    close: float | None
    atr: float | None
    sma20: float | None
    held_by: str | None = None  # strategy that opened the open position, if any


@dataclass
class Validated:
    accepted: list[dict[str, Any]] = field(default_factory=list)
    dropped: list[dict[str, Any]] = field(default_factory=list)


def _finite(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    f = float(value)
    return f if math.isfinite(f) else None


def extension_atr(facts: SymbolFacts) -> float | None:
    """How far the close is above its 20-day average, in ATRs (None if unknown)."""
    if facts.close is None or facts.sma20 is None or not facts.atr or facts.atr <= 0:
        return None
    return (facts.close - facts.sma20) / facts.atr


def validate_decisions(
    raw: Any,
    facts: Mapping[str, SymbolFacts],
    *,
    max_new_entries: int,
    strategy_name: str = "claude_trader",
) -> Validated:
    """Accept or drop each decision. ``facts`` keys are the symbols sent to Claude
    (the universe for this call); anything else is dropped."""
    out = Validated()

    def drop(item: Any, why: str) -> None:
        symbol = item.get("symbol") if isinstance(item, Mapping) else None
        action = item.get("action") if isinstance(item, Mapping) else None
        out.dropped.append(
            {"symbol": symbol if isinstance(symbol, str) else None, "action": action, "why": why}
        )

    if not isinstance(raw, list):
        out.dropped.append({"symbol": None, "action": None, "why": "decisions is not a list"})
        return out
    seen: set[str] = set()
    buys: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, Mapping):
            drop(item, "decision is not an object")
            continue
        symbol = item.get("symbol")
        if not isinstance(symbol, str) or not symbol.strip():
            drop(item, "missing symbol")
            continue
        symbol = symbol.strip().upper()
        if symbol not in facts:
            drop(item, f"{symbol} was not among the candidates sent")
            continue
        if symbol in seen:
            drop(item, f"duplicate decision for {symbol}")
            continue
        seen.add(symbol)
        action = item.get("action")
        if action not in ACTIONS:
            drop(item, f"unknown action {action!r}")
            continue
        reason = item.get("reason")
        if not isinstance(reason, str) or not reason.strip():
            drop(item, "missing reason")
            continue
        risks = item.get("key_risks")
        key_risks = (
            [str(r)[:200] for r in risks if isinstance(r, str)][:8]
            if isinstance(risks, list)
            else []
        )
        confidence = _finite(item.get("confidence"))
        if confidence is None or not 0.0 <= confidence <= 1.0:
            drop(item, "confidence must be a number within 0-1")
            continue
        horizon = item.get("horizon_sessions")
        if (
            isinstance(horizon, bool)
            or not isinstance(horizon, int)
            or not 1 <= horizon <= MAX_HORIZON_SESSIONS
        ):
            drop(item, f"horizon_sessions must be an integer within 1-{MAX_HORIZON_SESSIONS}")
            continue
        f = facts[symbol]
        decision: dict[str, Any] = {
            "symbol": symbol,
            "action": action,
            "entry": None,
            "stop": None,
            "target": None,
            "confidence": confidence,
            "horizon_sessions": horizon,
            "reason": reason.strip()[:MAX_REASON_CHARS],
            "key_risks": key_risks,
        }
        if action == "HOLD":
            out.accepted.append(decision)
            continue
        if action == "SELL":
            if f.held_by is None:
                drop(item, f"long only: no open position in {symbol} to sell")
            elif f.held_by != strategy_name:
                drop(
                    item,
                    f"{symbol} is held by strategy {f.held_by}; claude_trader may only "
                    "close positions it opened",
                )
            else:
                out.accepted.append(decision)
            continue
        # BUY
        if f.held_by is not None:
            drop(item, f"{symbol} is already held (by {f.held_by})")
            continue
        entry, stop, target = (_finite(item.get(k)) for k in ("entry", "stop", "target"))
        if entry is None or stop is None or target is None:
            drop(item, "BUY needs finite entry, stop and target")
            continue
        if not 0 < stop < entry < target:
            drop(item, "BUY requires 0 < stop < entry < target")
            continue
        if not f.atr or f.atr <= 0 or f.close is None:
            drop(item, "ATR or latest close unavailable; stop distance cannot be checked")
            continue
        distance = (entry - stop) / f.atr
        if not MIN_STOP_ATR <= distance <= MAX_STOP_ATR:
            drop(
                item,
                f"stop distance {distance:.2f} ATR outside {MIN_STOP_ATR:g}-{MAX_STOP_ATR:g} ATR",
            )
            continue
        if abs(entry - f.close) > MAX_EXTENSION_ATR * f.atr:
            drop(item, f"entry {entry:g} is more than 2 ATR from the latest close {f.close:g}")
            continue
        ext = extension_atr(f)
        if ext is not None and ext > MAX_EXTENSION_ATR:
            drop(item, f"close is {ext:.2f} ATR above its 20-day average (do not chase)")
            continue
        decision.update(entry=entry, stop=stop, target=target)
        buys.append(decision)
    buys.sort(key=lambda d: (-d["confidence"], d["symbol"]))
    for i, decision in enumerate(buys):
        if i < max_new_entries:
            out.accepted.append(decision)
        else:
            drop(
                decision,
                f"over max_new_entries_per_day ({max_new_entries}); lower confidence than "
                "the BUYs kept",
            )
    return out


def hold_all(symbols: Iterable[str], reason: str) -> list[dict[str, Any]]:
    """HOLD for every symbol with one shared reason (used when a session is skipped)."""
    return [
        {
            "symbol": s,
            "action": "HOLD",
            "entry": None,
            "stop": None,
            "target": None,
            "confidence": 0.0,
            "horizon_sessions": 1,
            "reason": reason[:MAX_REASON_CHARS],
            "key_risks": [],
        }
        for s in symbols
    ]
