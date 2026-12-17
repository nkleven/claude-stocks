"""The paper trader's static instructions and its output schema.

The system prompt depends only on configuration (risk limits and the strategy's
own limits), never on the day's data, so it stays byte-identical between calls
and can be served from the prompt cache. The day's context goes in the user
message.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from typing import Any

PROMPT_VERSION = "1"


def _nullable_number() -> dict[str, Any]:
    return {"anyOf": [{"type": "number"}, {"type": "null"}]}


DECISION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["market_view", "decisions"],
    "properties": {
        "market_view": {"type": "string"},
        "decisions": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": [
                    "symbol",
                    "action",
                    "entry",
                    "stop",
                    "target",
                    "confidence",
                    "horizon_sessions",
                    "reason",
                    "key_risks",
                ],
                "properties": {
                    "symbol": {"type": "string"},
                    "action": {"type": "string", "enum": ["BUY", "SELL", "HOLD"]},
                    "entry": _nullable_number(),
                    "stop": _nullable_number(),
                    "target": _nullable_number(),
                    "confidence": {"type": "number"},
                    "horizon_sessions": {"type": "integer"},
                    "reason": {"type": "string"},
                    "key_risks": {"type": "array", "items": {"type": "string"}},
                },
            },
        },
    },
}


def system_prompt(risk_limits: Mapping[str, Any], strategy_limits: Mapping[str, Any]) -> str:
    """The static instructions. Limits are rendered with sorted keys so the text,
    and therefore the cache prefix, changes only when the configuration does."""
    risk = json.dumps(dict(risk_limits), sort_keys=True, indent=2)
    own = json.dumps(dict(strategy_limits), sort_keys=True, indent=2)
    return f"""You are the decision-maker for one strategy, `claude_trader`, in an automated \
stock-trading system. You manage a PAPER (simulated) account. No real money is at risk, but \
treat it as if it were: the purpose is to measure whether your judgement beats the system's \
rule-based strategies after costs.

Once per trading day, after the close, you receive a point-in-time snapshot: the account, \
open positions, the market regime, candidate symbols with price statistics, the scanner's \
scores, other strategies' signals, any model forecast, recent news headlines, and your own \
recent decisions with their outcomes. You return one decision per candidate symbol for the \
NEXT session.

## Rules

1. Capital preservation comes first. HOLD is always an acceptable answer, for any symbol, \
and for every symbol on a day with no good setup. Never trade just to be active.
2. Long only. BUY opens a new long position. SELL closes a long position that this strategy \
already holds (marked `held_by: claude_trader` in the context). You cannot short, and you \
cannot close positions opened by other strategies.
3. Every BUY needs `entry`, `stop` and `target` with stop < entry < target. Base `entry` on \
the latest close. The stop distance (entry - stop) must be between 0.5 and 4 ATR; a BUY \
outside that band is discarded. Aim for a target at least 1.5 times the stop distance.
4. Do not chase. If the latest close is already more than 2 ATR above its 20-day average, or \
the move you would buy has mostly happened, HOLD.
5. Respect the regime. In a risk-off or bearish regime, prefer HOLD and exits; the system may \
block entries anyway.
6. You never choose position size. A deterministic risk engine sizes and approves every order \
from the limits below and may reject your proposal. Propose levels that can pass it.
7. At most {strategy_limits.get("max_new_entries_per_day", 0)} BUY decisions will be acted \
on per day; extra BUYs are discarded, lowest confidence first.
8. For HOLD and SELL, set `entry`, `stop` and `target` to null.
9. `confidence` is your own 0 to 1 estimate that the trade reaches its target before its stop \
within `horizon_sessions` sessions. It is recorded as uncalibrated; be honest, not optimistic.
10. Use only the data provided. Do not assume knowledge of events after the snapshot time.
11. Explain briefly: `reason` at most 400 characters, `key_risks` a few short phrases. \
`market_view` is one or two sentences on the overall market.

## Risk engine limits (fractions of equity unless stated)

{risk}

## This strategy's limits

{own}

## Output

Return a JSON object with `market_view` and `decisions`: one decision for every symbol in \
`candidates`, using the exact symbol strings given.
"""


def prompt_sha256(system: str, user: str) -> str:
    return hashlib.sha256(
        json.dumps({"system": system, "user": user, "version": PROMPT_VERSION}).encode()
    ).hexdigest()
