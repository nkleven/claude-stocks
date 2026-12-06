"""Rule-based corporate event detection.

Sources and what is detected:

* **news headlines** (regular expressions, confidence 0.4-0.6): earnings
  reports, beats and misses, guidance raised or lowered, mergers and
  acquisitions, analyst upgrades and downgrades, price-target changes;
* **earnings records**: the EPS surprise when both estimate and actual are known
  (confidence 1.0);
* **SEC filings**: 8-K items (results, material agreements, completed
  acquisitions, bankruptcy, impairments, delisting notices, restatements,
  executive changes) and merger-related forms (confidence 0.9).

Every event keeps when its source became available, so it can be used point in
time. ``direction`` is +1 / -1 only where the event is unambiguous for the
issuer's shareholders, otherwise 0. Headline rules are keyword matches: they
will mislabel some stories ("upgrades its software" is not an analyst
upgrade); the matched text is stored with each event.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Any

from backend.core.calendar import NY

DETECTOR_VERSION = "rules-v1"


@dataclass(frozen=True)
class Event:
    symbol: str
    event_type: str
    direction: int
    source: str  # news | earnings | sec_filing
    source_ref: str
    title: str
    occurred_at: datetime
    available_at: datetime
    confidence: float
    details: dict[str, Any] = field(default_factory=dict)

    def row(self, now: datetime) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "event_type": self.event_type,
            "direction": self.direction,
            "source": self.source,
            "source_ref": self.source_ref,
            "title": self.title[:2000],
            "occurred_at": self.occurred_at,
            "available_at": self.available_at,
            "confidence": self.confidence,
            "detector_version": DETECTOR_VERSION,
            "details": self.details,
            "created_at": now,
        }


_TARGET = r"(estimates?|expectations|forecasts?|consensus|views?)"
_GUIDE = r"(guidance|outlook|forecast)"

NEWS_RULES: tuple[tuple[str, int, float, re.Pattern[str]], ...] = tuple(
    (name, direction, confidence, re.compile(pattern, re.IGNORECASE))
    for name, direction, confidence, pattern in (
        (
            "guidance_raised",
            1,
            0.6,
            rf"\b(raises|raised|lifts|lifted|boosts|boosted|ups|hikes|hiked|increases|increased)"
            rf"\b[^.;]{{0,40}}\b{_GUIDE}",
        ),
        (
            "guidance_lowered",
            -1,
            0.6,
            rf"\b(cuts|cut|lowers|lowered|reduces|reduced|slashes|slashed|trims|trimmed|"
            rf"withdraws|withdrew|suspends|suspended)\b[^.;]{{0,40}}\b{_GUIDE}",
        ),
        (
            "earnings_beat",
            1,
            0.6,
            rf"\b(beats?|tops?|topped|exceeds?|exceeded|surpass(es|ed)?)\b[^.;]{{0,40}}\b{_TARGET}",
        ),
        (
            "earnings_miss",
            -1,
            0.6,
            rf"\b(miss(es|ed)?|falls? short of|fell short of|trails?|trailed)\b"
            rf"[^.;]{{0,40}}\b{_TARGET}",
        ),
        (
            "earnings_report",
            0,
            0.5,
            r"\b(earnings|quarterly results|q[1-4] (results|earnings|revenue|profit)|"
            r"(first|second|third|fourth)[- ]quarter (results|earnings|profit|revenue))\b",
        ),
        (
            "merger_acquisition",
            0,
            0.5,
            r"\b(acquires?|acquired|acquisition|merger|merges?|merged|takeover|buyout|"
            r"(agrees?|agreed|deal|offer|bid) to (buy|acquire))\b",
        ),
        (
            "price_target_raised",
            1,
            0.5,
            r"\b(raises|raised|lifts|lifted|boosts|boosted|ups|hikes)\b[^.;]{0,30}\bprice target"
            r"|\bprice target\b[^.;]{0,20}\b(raised|increased|lifted)\b",
        ),
        (
            "price_target_lowered",
            -1,
            0.5,
            r"\b(cuts|cut|lowers|lowered|trims|trimmed|reduces|reduced)\b[^.;]{0,30}\bprice target"
            r"|\bprice target\b[^.;]{0,20}\b(cut|lowered|reduced|trimmed)\b",
        ),
        ("analyst_upgrade", 1, 0.4, r"\bupgrade[sd]?\b"),
        ("analyst_downgrade", -1, 0.4, r"\bdowngrade[sd]?\b"),
    )
)


def news_events(
    *,
    article_id: int,
    symbols: list[str],
    headline: str,
    published_at: datetime,
    available_at: datetime,
) -> list[Event]:
    """Events found in one headline, for each linked symbol (headlines only: summaries
    often recap older news)."""
    out = []
    for name, direction, confidence, pattern in NEWS_RULES:
        match = pattern.search(headline)
        if match is None:
            continue
        for symbol in symbols:
            out.append(
                Event(
                    symbol=symbol,
                    event_type=name,
                    direction=direction,
                    source="news",
                    source_ref=str(article_id),
                    title=headline,
                    occurred_at=published_at,
                    available_at=available_at,
                    confidence=confidence,
                    details={"matched": match.group(0)},
                )
            )
    return out


# When an earnings release is assumed to be public (conservative: no earlier than
# releases usually are; "unknown" waits until the end of the report date).
EARNINGS_RELEASE_TIME = {
    "bmo": time(9, 30),
    "dmh": time(16, 0),
    "amc": time(18, 0),
    "unknown": time(23, 59),
}


def earnings_available_at(report_date: date, time_of_day: str) -> datetime:
    t = EARNINGS_RELEASE_TIME.get(time_of_day, EARNINGS_RELEASE_TIME["unknown"])
    return datetime.combine(report_date, t, tzinfo=NY)


def earnings_event(
    *,
    record_id: int,
    symbol: str,
    report_date: date,
    time_of_day: str,
    eps_estimate: float | None,
    eps_actual: float | None,
    fiscal_year: int | None = None,
    fiscal_quarter: int | None = None,
) -> Event | None:
    if eps_estimate is None or eps_actual is None:
        return None
    diff = eps_actual - eps_estimate
    tolerance = 0.005 * max(abs(eps_estimate), 0.01)
    direction = 0 if abs(diff) <= tolerance else (1 if diff > 0 else -1)
    surprise = diff / abs(eps_estimate) if eps_estimate else None
    when = earnings_available_at(report_date, time_of_day)
    period = f" Q{fiscal_quarter} {fiscal_year}" if fiscal_quarter and fiscal_year else ""
    word = {1: "beat", -1: "missed", 0: "matched"}[direction]
    return Event(
        symbol=symbol,
        event_type="earnings_surprise",
        direction=direction,
        source="earnings",
        source_ref=str(record_id),
        title=f"{symbol}{period} EPS {eps_actual:g} {word} the {eps_estimate:g} estimate",
        occurred_at=when,
        available_at=when,
        confidence=1.0,
        details={
            "eps_estimate": eps_estimate,
            "eps_actual": eps_actual,
            "surprise_pct": surprise,
            "time_of_day": time_of_day,
            "available_at_estimated": True,
        },
    )


EIGHT_K_ITEMS: dict[str, tuple[str, int]] = {
    "1.01": ("material_agreement", 0),
    "1.03": ("bankruptcy", -1),
    "2.01": ("merger_acquisition", 0),
    "2.02": ("earnings_report", 0),
    "2.06": ("impairment", -1),
    "3.01": ("delisting_notice", -1),
    "4.01": ("auditor_change", 0),
    "4.02": ("restatement", -1),
    "5.02": ("executive_change", 0),
}
FORM_EVENTS: dict[str, tuple[str, int]] = {
    "S-4": ("merger_acquisition", 0),
    "DEFM14A": ("merger_acquisition", 0),
    "PREM14A": ("merger_acquisition", 0),
    "SC 13D": ("activist_stake", 0),
}


def filing_events(
    *,
    filing_id: int,
    symbol: str,
    form: str,
    items: list[str],
    accession_number: str,
    accepted_at: datetime,
    available_at: datetime,
    description: str | None = None,
) -> list[Event]:
    found: list[tuple[str, int, dict[str, Any]]] = []
    base = form.removesuffix("/A")
    if base == "8-K":
        for item in items:
            if item in EIGHT_K_ITEMS:
                name, direction = EIGHT_K_ITEMS[item]
                found.append((name, direction, {"item": item}))
    elif base in FORM_EVENTS:
        name, direction = FORM_EVENTS[base]
        found.append((name, direction, {}))
    return [
        Event(
            symbol=symbol,
            event_type=name,
            direction=direction,
            source="sec_filing",
            source_ref=str(filing_id),
            title=f"{form} {accession_number}" + (f": {description}" if description else ""),
            occurred_at=accepted_at,
            available_at=available_at,
            confidence=0.9,
            details={"form": form, "accession_number": accession_number, **extra},
        )
        for name, direction, extra in found
    ]


def days_ago(now: datetime, days: int) -> datetime:
    return now - timedelta(days=days)
