"""Validation of incoming market data.

ERROR issues reject the row; WARNING issues keep it and record the issue. Bars whose
period has not finished yet (e.g. today's daily bar during the session) are *skipped*,
never stored, so a partial bar can never be persisted as a final one.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from backend.core.calendar import TradingCalendar
from backend.core.config import DataQualityConfig
from backend.core.enums import IssueSeverity, Timeframe
from backend.data.models import Bar, Quote

# Allowed clock skew between our clock and a provider's timestamps.
CLOCK_SKEW_SECONDS = 5.0
_REL_TOL = 1e-6


@dataclass(frozen=True, slots=True)
class ValidationIssue:
    code: str
    severity: IssueSeverity
    message: str
    symbol: str | None = None
    ts: datetime | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "severity": self.severity.value,
            "message": self.message,
            "symbol": self.symbol,
            "ts": self.ts.isoformat() if self.ts else None,
        }


@dataclass
class BarValidationResult:
    valid: list[Bar] = field(default_factory=list)
    rejected: list[tuple[Bar, ValidationIssue]] = field(default_factory=list)
    warnings: list[ValidationIssue] = field(default_factory=list)
    skipped_incomplete: list[Bar] = field(default_factory=list)

    @property
    def issues(self) -> list[ValidationIssue]:
        return [issue for _, issue in self.rejected] + self.warnings


def _finite_positive(x: float | None) -> bool:
    return x is not None and math.isfinite(x) and x > 0


def _check_bar(
    bar: Bar,
    now: datetime,
    calendar: TradingCalendar,
    allow_extended_hours: bool,
) -> ValidationIssue | None:
    def err(code: str, msg: str) -> ValidationIssue:
        return ValidationIssue(code, IssueSeverity.ERROR, msg, bar.symbol, bar.ts)

    if bar.ts.tzinfo is None:
        return err("naive_timestamp", "timestamp has no timezone")
    prices = (bar.open, bar.high, bar.low, bar.close)
    if not all(isinstance(p, (int, float)) and math.isfinite(p) for p in prices):
        return err("non_finite_price", f"non-finite price in {prices}")
    if not all(p > 0 for p in prices):
        return err("non_positive_price", f"non-positive price in {prices}")
    if bar.high < bar.low:
        return err("high_below_low", f"high {bar.high} < low {bar.low}")
    tol = _REL_TOL * bar.high
    if bar.high + tol < max(bar.open, bar.close):
        return err("high_below_open_close", f"high {bar.high} below open/close")
    if bar.low - tol > min(bar.open, bar.close):
        return err("low_above_open_close", f"low {bar.low} above open/close")
    if not (isinstance(bar.volume, (int, float)) and math.isfinite(bar.volume)) or bar.volume < 0:
        return err("invalid_volume", f"invalid volume {bar.volume}")
    if (bar.ts - now).total_seconds() > CLOCK_SKEW_SECONDS:
        return err("future_timestamp", f"bar timestamp {bar.ts.isoformat()} is in the future")

    if bar.timeframe is Timeframe.DAY_1:
        d = calendar.local_date(bar.ts)
        if bar.ts != calendar.daily_bar_timestamp(d):
            return err("misaligned_timestamp", "daily bar not stamped at 00:00 America/New_York")
        if not calendar.is_session(d):
            reason = calendar.holiday_name(d) or "weekend"
            return err("non_session_date", f"daily bar on non-trading day {d} ({reason})")
    else:
        step = int(bar.timeframe.duration.total_seconds() // 60)
        if bar.ts.second or bar.ts.microsecond or bar.ts.minute % min(step, 60):
            return err("misaligned_timestamp", f"timestamp not aligned to {bar.timeframe}")
        d = calendar.local_date(bar.ts)
        if not calendar.is_session(d):
            return err("non_session_date", f"intraday bar on non-trading day {d}")
        s = calendar.session(d)
        start = s.pre_market_open if allow_extended_hours else s.open
        end = s.after_hours_close if allow_extended_hours else s.close
        if bar.timeframe is Timeframe.HOUR_1:
            start = start.replace(minute=0)
        if not (start <= bar.ts < end):
            return err("outside_session", "intraday bar outside trading hours")
    return None


def validate_bars(
    bars: Sequence[Bar],
    *,
    now: datetime,
    calendar: TradingCalendar,
    quality: DataQualityConfig,
    previous_close: float | None = None,
) -> BarValidationResult:
    """Validate one symbol/timeframe/adjustment series. Output ``valid`` is sorted by ts."""
    result = BarValidationResult()
    seen: dict[tuple[str, str, datetime], Bar] = {}
    ordered = sorted(bars, key=lambda b: (b.symbol, b.ts))

    for bar in ordered:
        issue = _check_bar(bar, now, calendar, quality.allow_extended_hours)
        if issue is not None:
            result.rejected.append((bar, issue))
            continue
        key = (bar.symbol, bar.timeframe.value, bar.ts)
        if key in seen:
            same = seen[key] == bar
            result.rejected.append(
                (
                    bar,
                    ValidationIssue(
                        "duplicate",
                        IssueSeverity.ERROR,
                        "duplicate bar in batch" + ("" if same else " with conflicting values"),
                        bar.symbol,
                        bar.ts,
                    ),
                )
            )
            continue
        if calendar.bar_available_at(bar.ts, bar.timeframe) > now:
            result.skipped_incomplete.append(bar)
            continue
        seen[key] = bar
        result.valid.append(bar)

    prev = previous_close
    for bar in result.valid:
        if prev is not None and prev > 0:
            move = bar.close / prev - 1
            if abs(move) > quality.large_move_warning_pct:
                result.warnings.append(
                    ValidationIssue(
                        "large_move",
                        IssueSeverity.WARNING,
                        f"close moved {move:+.1%} vs previous bar; verify (split? bad tick?)",
                        bar.symbol,
                        bar.ts,
                    )
                )
        if bar.volume == 0 and bar.timeframe is Timeframe.DAY_1:
            result.warnings.append(
                ValidationIssue(
                    "zero_volume",
                    IssueSeverity.WARNING,
                    "daily bar with zero volume",
                    bar.symbol,
                    bar.ts,
                )
            )
        if bar.vwap is not None and not (bar.low * (1 - 1e-4) <= bar.vwap <= bar.high * (1 + 1e-4)):
            result.warnings.append(
                ValidationIssue(
                    "vwap_outside_range",
                    IssueSeverity.WARNING,
                    f"vwap {bar.vwap} outside [{bar.low}, {bar.high}]",
                    bar.symbol,
                    bar.ts,
                )
            )
        prev = bar.close
    return result


def validate_quote(
    quote: Quote, *, now: datetime, quality: DataQualityConfig
) -> list[ValidationIssue]:
    """Return issues for a quote. ERROR issues mean the quote must not be used."""
    issues: list[ValidationIssue] = []

    def add(code: str, severity: IssueSeverity, msg: str) -> None:
        issues.append(ValidationIssue(code, severity, msg, quote.symbol, quote.ts))

    for name in ("bid", "ask", "last"):
        value = getattr(quote, name)
        if value is not None and (not math.isfinite(value) or value < 0):
            add("invalid_price", IssueSeverity.ERROR, f"{name} is invalid: {value}")
    if not any(_finite_positive(v) for v in (quote.bid, quote.ask, quote.last)):
        add("empty_quote", IssueSeverity.ERROR, "quote has no usable price")
    if _finite_positive(quote.bid) and _finite_positive(quote.ask):
        assert quote.bid is not None and quote.ask is not None
        if quote.bid > quote.ask:
            add("crossed_quote", IssueSeverity.ERROR, f"bid {quote.bid} > ask {quote.ask}")
        elif quote.bid == quote.ask:
            add("locked_quote", IssueSeverity.WARNING, "bid equals ask")
        spread_pct = quote.spread_pct
        if spread_pct is not None and spread_pct > quality.wide_spread_warning_pct:
            add("wide_spread", IssueSeverity.WARNING, f"spread {spread_pct:.2%} of mid")
    if (quote.ts - now).total_seconds() > CLOCK_SKEW_SECONDS:
        add("future_timestamp", IssueSeverity.ERROR, "quote timestamp is in the future")
    elif quote.age_seconds(now) > quality.max_quote_age_seconds:
        add(
            "stale_quote",
            IssueSeverity.WARNING,
            f"quote is {quote.age_seconds(now):.0f}s old (max {quality.max_quote_age_seconds}s)",
        )
    return issues
