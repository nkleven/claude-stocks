"""A small, failure-tolerant wrapper around the Anthropic Python SDK.

One method, ``structured``: send a cached system prompt and a user message, ask
for JSON matching a schema (``output_config.format``) and return an ``LLMResult``.
It never raises for API or parsing problems: every outcome (success, refusal,
truncation, timeout, malformed JSON, any API error) comes back as a status, with
the token usage and estimated cost whenever the API reported them, so the caller
can record the attempt and fall back to doing nothing.
"""

from __future__ import annotations

import json
import math
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal

from backend.core.logging import get_logger, redact

log = get_logger(__name__)

DEFAULT_MODEL = "claude-opus-5-5"
FALLBACK_BETA = "server-side-fallback-2026-07-01"
TIMEOUT_SECONDS = 90.0
MAX_RETRIES = 2
MAX_TOKENS = 32_000

Effort = Literal["low", "medium", "high", "xhigh", "max"]
Status = Literal["ok", "refusal", "max_tokens", "malformed", "timeout", "api_error"]

# USD per million tokens: (input, output, cache read, cache write [5-minute TTL]).
# Estimates for a budget guard, not an invoice. A model not listed here (for
# example a server-side fallback model) is priced at the most expensive row so
# the budget errs on the side of stopping early.
PRICES_PER_MTOK: dict[str, tuple[float, float, float, float]] = {
    "claude-opus-5-5": (4.00, 20.00, 0.20, 5.00),
    "claude-opus-5": (5.00, 25.00, 0.50, 6.25),
    "claude-opus-4-8": (5.00, 25.00, 0.50, 6.25),
    "claude-sonnet-5-5": (2.00, 10.00, 0.10, 2.50),
    "claude-fable-5-2": (8.00, 40.00, 0.20, 10.00),
}
_MOST_EXPENSIVE = max(PRICES_PER_MTOK.values(), key=lambda p: p[1])


@dataclass(frozen=True)
class LLMUsage:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_input_tokens: int = 0
    cache_creation_input_tokens: int = 0

    def cost_usd(self, model: str | None) -> float:
        price_in, price_out, price_read, price_write = PRICES_PER_MTOK.get(
            model or "", _MOST_EXPENSIVE
        )
        return round(
            (
                self.input_tokens * price_in
                + self.output_tokens * price_out
                + self.cache_read_input_tokens * price_read
                + self.cache_creation_input_tokens * price_write
            )
            / 1_000_000,
            6,
        )

    def as_dict(self) -> dict[str, int]:
        return {
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cache_read_input_tokens": self.cache_read_input_tokens,
            "cache_creation_input_tokens": self.cache_creation_input_tokens,
        }


@dataclass(frozen=True)
class LLMResult:
    status: Status
    data: dict[str, Any] | None = None
    raw_text: str = ""
    model: str | None = None  # the model that actually answered (response.model)
    stop_reason: str | None = None
    usage: LLMUsage = field(default_factory=LLMUsage)
    cost_usd: float = 0.0
    error: str | None = None
    request_id: str | None = None
    duration_ms: int = 0

    @property
    def ok(self) -> bool:
        return self.status == "ok" and self.data is not None


def _usage(raw: Any) -> LLMUsage:
    if raw is None:
        return LLMUsage()

    def n(name: str) -> int:
        value = getattr(raw, name, None)
        return int(value) if isinstance(value, int | float) and math.isfinite(value) else 0

    return LLMUsage(
        input_tokens=n("input_tokens"),
        output_tokens=n("output_tokens"),
        cache_read_input_tokens=n("cache_read_input_tokens"),
        cache_creation_input_tokens=n("cache_creation_input_tokens"),
    )


class ClaudeClient:
    """Structured-output calls to one Claude model.

    ``sdk`` is an ``anthropic.Anthropic``-compatible client; tests pass a fake.
    Without one, the official SDK is built with the given key, a 90-second
    timeout and the SDK's own retries.
    """

    def __init__(
        self,
        api_key: str,
        *,
        model: str = DEFAULT_MODEL,
        effort: Effort = "high",
        timeout: float = TIMEOUT_SECONDS,
        max_retries: int = MAX_RETRIES,
        sdk: Any = None,
        monotonic: Callable[[], float] = time.monotonic,
    ):
        if not api_key:
            raise ValueError("an API key is required")
        self.model = model
        self.effort = effort
        self._monotonic = monotonic
        if sdk is None:
            import anthropic

            sdk = anthropic.Anthropic(api_key=api_key, timeout=timeout, max_retries=max_retries)
        self._sdk = sdk

    def structured(
        self,
        *,
        system: str,
        user: str,
        schema: dict[str, Any],
        max_tokens: int = MAX_TOKENS,
    ) -> LLMResult:
        started = self._monotonic()

        def elapsed() -> int:
            return int((self._monotonic() - started) * 1000)

        try:
            with self._sdk.beta.messages.stream(
                model=self.model,
                max_tokens=max_tokens,
                system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
                messages=[{"role": "user", "content": user}],
                thinking={"type": "adaptive"},
                output_config={
                    "effort": self.effort,
                    "format": {"type": "json_schema", "schema": schema},
                },
                betas=[FALLBACK_BETA],
                fallbacks="default",
            ) as stream:
                message = stream.get_final_message()
        except Exception as exc:  # the SDK's typed errors and anything else
            return LLMResult(
                status=_error_status(exc),
                error=redact(f"{type(exc).__name__}: {exc}")[:1000],
                request_id=getattr(exc, "request_id", None),
                duration_ms=elapsed(),
            )
        usage = _usage(getattr(message, "usage", None))
        model = getattr(message, "model", None) or self.model
        stop_reason = getattr(message, "stop_reason", None)
        text = "".join(
            getattr(block, "text", "") or ""
            for block in getattr(message, "content", None) or []
            if getattr(block, "type", None) == "text"
        )
        common: dict[str, Any] = {
            "raw_text": text,
            "model": model,
            "stop_reason": stop_reason,
            "usage": usage,
            "cost_usd": usage.cost_usd(model),
            "request_id": getattr(message, "_request_id", None),
            "duration_ms": elapsed(),
        }
        # Check why generation stopped before trusting the content.
        if stop_reason == "refusal":
            details = getattr(message, "stop_details", None)
            category = getattr(details, "category", None) if details is not None else None
            return LLMResult(status="refusal", error=f"refused (category: {category})", **common)
        if stop_reason == "max_tokens":
            return LLMResult(status="max_tokens", error="output truncated at max_tokens", **common)
        try:
            data = json.loads(text)
        except (TypeError, ValueError) as exc:
            return LLMResult(status="malformed", error=f"invalid JSON: {exc}"[:500], **common)
        if not isinstance(data, dict):
            return LLMResult(status="malformed", error="the JSON is not an object", **common)
        return LLMResult(status="ok", data=data, **common)


def _error_status(exc: Exception) -> Status:
    try:
        import anthropic
    except ImportError:  # pragma: no cover - the SDK is a declared dependency
        return "api_error"
    if isinstance(exc, anthropic.APITimeoutError | TimeoutError):
        return "timeout"
    return "api_error"
