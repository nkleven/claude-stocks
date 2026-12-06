"""News and filing sentiment.

Two sources, kept separate and combined only by a plain average:

* **provider** sentiment, when the news provider supplies one (Alpha Vantage
  per-ticker scores in [-1, 1]; Polygon per-ticker positive/neutral/negative
  labels mapped to 1/0/-1);
* **local** sentiment from ``LexiconSentiment``: a small, transparent finance
  word list with negation handling. It is a fallback, not a language model: it
  misses sarcasm, context ("cuts costs" counts as negative) and anything not in
  the list. Every score carries the words that produced it, so it can be checked.
  A finance transformer (e.g. FinBERT) could replace it behind the same
  interface; none is bundled.

Aggregates are point-in-time: only items available at or before ``as_of`` count,
weighted by an exponential decay on their age.
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

LEXICON_METHOD = "lexicon"
LEXICON_VERSION = "lex-v1"

POSITIVE = frozenset(
    """
    beat beats beating exceed exceeds exceeded exceeding surpass surpasses surpassed top tops
    topped outperform outperforms outperformed outperforming record records growth grew grow
    grows growing gain gains gained rise rises rose rising jump jumps jumped surge surges
    surged soar soars soared rally rallies rallied upgrade upgrades upgraded strong stronger
    strongest robust profit profits profitable profitability improve improves improved
    improvement improving expand expands expanded expansion boost boosts boosted win wins won
    award awarded awards approval approved approves upbeat optimistic optimism bullish
    accelerate accelerates accelerated accelerating breakthrough buyback buybacks repurchase
    success successful favorable upside positive tailwind tailwinds resilient rebound rebounds
    rebounded recovery recovers recovered momentum
    """.split()
)

NEGATIVE = frozenset(
    """
    miss misses missed decline declines declined declining fall falls fell falling drop drops
    dropped plunge plunges plunged slump slumps slumped tumble tumbles tumbled sink sinks sank
    slide slides slid loss losses lose loses losing weak weaker weakest weakness downgrade
    downgrades downgraded cut cuts cutting lowered lowers lowering lawsuit lawsuits sued sues
    probe probes investigation investigations subpoena fraud scandal recall recalls recalled
    bankruptcy bankrupt default defaults defaulted layoff layoffs warning warns warned halt
    halted suspend suspends suspended delist delisted restate restates restatement impairment
    writedown writedowns shortfall disappointing disappoint disappoints disappointed bearish
    pessimistic downturn slowdown concern concerns worse worst underperform underperforms
    underperformed negative penalty penalties breach outage deficit dilution dilutive
    headwind headwinds plummet plummets plummeted crash crashes crashed
    """.split()
)

NEGATORS = frozenset("not no never without neither nor fail fails failed cannot".split())
NEGATION_SCOPE = 3
LABEL_THRESHOLD = 0.15
_TOKEN = re.compile(r"[a-z]+(?:'[a-z]+)?")


@dataclass(frozen=True)
class SentimentScore:
    score: float  # -1 .. 1
    label: str  # positive | negative | neutral
    positive: int
    negative: int
    matched: tuple[str, ...] = field(default_factory=tuple)
    method: str = LEXICON_METHOD
    version: str = LEXICON_VERSION

    def as_dict(self) -> dict[str, Any]:
        return {
            "score": self.score,
            "label": self.label,
            "positive": self.positive,
            "negative": self.negative,
            "matched": list(self.matched),
            "method": self.method,
            "version": self.version,
        }


def label_for(score: float) -> str:
    if score > LABEL_THRESHOLD:
        return "positive"
    if score < -LABEL_THRESHOLD:
        return "negative"
    return "neutral"


class LexiconSentiment:
    """Counts finance-positive and -negative words; a negator within the three
    preceding words flips a word's polarity. score = (pos - neg) / (pos + neg + 2),
    which stays near 0 when only one or two words matched."""

    method = LEXICON_METHOD
    version = LEXICON_VERSION

    def score(self, text: str) -> SentimentScore:
        tokens = _TOKEN.findall(text.lower())
        pos = neg = 0
        matched = []
        negate_until = -1
        for i, tok in enumerate(tokens):
            if tok in NEGATORS or tok.endswith("n't"):
                negate_until = i + NEGATION_SCOPE
                continue
            polarity = 1 if tok in POSITIVE else -1 if tok in NEGATIVE else 0
            if polarity == 0:
                continue
            negated = i <= negate_until
            if negated:
                polarity = -polarity
            if polarity > 0:
                pos += 1
            else:
                neg += 1
            matched.append(f"not {tok}" if negated else tok)
        score = (pos - neg) / (pos + neg + 2)
        return SentimentScore(round(score, 6), label_for(score), pos, neg, tuple(matched))


LEXICON = LexiconSentiment()


def article_text(headline: str, summary: str | None) -> str:
    return f"{headline}. {summary or ''}".strip()


def provider_score(symbol: str, provider_sentiment: Mapping[str, Any] | None) -> float | None:
    """The provider's sentiment for ``symbol`` in [-1, 1], or None if it gave none."""
    if not provider_sentiment:
        return None
    tickers = provider_sentiment.get("tickers")
    if isinstance(tickers, list):  # Alpha Vantage
        for t in tickers:
            if str(t.get("ticker", "")).upper() == symbol and t.get("score") is not None:
                return _clip(float(t["score"]))
        overall = provider_sentiment.get("overall_score")
        return _clip(float(overall)) if overall is not None else None
    insights = provider_sentiment.get("insights")
    if isinstance(insights, list):  # Polygon
        mapping = {"positive": 1.0, "neutral": 0.0, "negative": -1.0}
        for t in insights:
            if str(t.get("ticker", "")).upper() == symbol:
                return mapping.get(str(t.get("sentiment", "")).lower())
    return None


def _clip(x: float) -> float | None:
    if not math.isfinite(x):
        return None
    return max(-1.0, min(1.0, x))


def combined_score(local: float, provider: float | None) -> float:
    return local if provider is None else (local + provider) / 2


@dataclass(frozen=True)
class ScoredItem:
    available_at: datetime
    score: float
    local: float
    provider: float | None
    ref: str = ""
    title: str = ""


def aggregate(
    items: Iterable[ScoredItem],
    as_of: datetime,
    *,
    lookback_hours: float,
    half_life_hours: float,
) -> dict[str, Any]:
    """Time-decayed mean of the scores available in ``(as_of - lookback, as_of]``."""
    start = as_of - timedelta(hours=lookback_hours)
    window = [i for i in items if start < i.available_at <= as_of]
    if not window:
        return {
            "score": None,
            "label": None,
            "count": 0,
            "positive": 0,
            "negative": 0,
            "neutral": 0,
            "with_provider_score": 0,
            "latest_available_at": None,
        }
    decay = math.log(2) / half_life_hours
    weights = [math.exp(-decay * (as_of - i.available_at).total_seconds() / 3600) for i in window]
    score = sum(w * i.score for w, i in zip(weights, window, strict=True)) / sum(weights)
    labels = [label_for(i.score) for i in window]
    return {
        "score": round(score, 6),
        "label": label_for(score),
        "count": len(window),
        "positive": labels.count("positive"),
        "negative": labels.count("negative"),
        "neutral": labels.count("neutral"),
        "with_provider_score": sum(i.provider is not None for i in window),
        "latest_available_at": max(i.available_at for i in window).isoformat(),
    }
