"""The point-in-time snapshot sent to Claude.

Every query is bounded by ``as_of``: bars and news by when they became
available, account snapshots, regimes, scanner runs and signals by their
decision time, trades by when they opened and closed. Nothing recorded after
``as_of`` can reach the prompt (tested in ``tests/unit/test_claude_trader.py``).
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

import pandas as pd
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from backend.ai.sentiment import LEXICON, article_text
from backend.core.calendar import TradingCalendar
from backend.core.config import TradingConfig
from backend.database.models import (
    AccountSnapshot,
    ClaudeTraderCall,
    Instrument,
    MarketRegimeRecord,
    NewsArticle,
    NewsArticleSymbol,
    ScannerCandidate,
    ScannerRun,
    SignalRecord,
    Trade,
)
from backend.database.repositories.market import BarRepository, InstrumentRepository
from backend.strategies import indicators as ind
from backend.strategies.base import last
from backend.strategies.claude_trader.validation import SymbolFacts

BARS = 260
NEWS_PER_SYMBOL = 3
HISTORY = 10
SIGNAL_LOOKBACK = timedelta(days=5)


@dataclass(frozen=True)
class BuiltContext:
    payload: dict[str, Any]
    facts: dict[str, SymbolFacts]

    @property
    def symbols(self) -> list[str]:
        return list(self.payload["candidates"])


def _num(value: Any, digits: int = 4) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return round(f, digits) if math.isfinite(f) else None


def _compact(value: Any, depth: int = 0) -> Any:
    """Keep numbers, short strings, booleans and small nested structures; drop the rest
    (for example chart arrays), so the prompt stays small and readable."""
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, int | float):
        return _num(value)
    if isinstance(value, str):
        return value[:240]
    if depth >= 2:
        return None
    if isinstance(value, Mapping):
        out = {}
        for k, v in list(value.items())[:20]:
            c = _compact(v, depth + 1)
            if c is not None and c != {} and c != []:
                out[str(k)] = c
        return out
    if isinstance(value, list | tuple):
        items = [_compact(v, depth + 1) for v in value[:8]]
        return [v for v in items if v is not None]
    return None


def bar_stats(frame: pd.DataFrame) -> dict[str, Any]:
    """Compact daily-bar summary: returns, trend distance, ATR, RSI and volume."""
    if frame is None or len(frame) == 0:
        return {"bars": 0}
    close = frame["close"].astype(float)
    high, low = frame["high"].astype(float), frame["low"].astype(float)
    volume = frame["volume"].astype(float)
    c = float(close.iloc[-1])

    def ret(n: int) -> float | None:
        return _num(c / float(close.iloc[-1 - n]) - 1) if len(close) > n else None

    def dist(n: int) -> float | None:
        value = last(ind.sma(close, n)) if len(close) >= n else None
        return _num(c / value - 1) if value else None

    atr = last(ind.atr(high, low, close, 14)) if len(close) > 14 else None
    prior_volume = volume.iloc[-21:-1]
    avg_volume = float(prior_volume.mean()) if len(prior_volume) else None
    return {
        "bars": len(frame),
        "last_bar": frame.index[-1].date().isoformat(),
        "close": _num(c),
        "return_5d": ret(5),
        "return_20d": ret(20),
        "return_60d": ret(60),
        "vs_sma20": dist(20),
        "vs_sma50": dist(50),
        "vs_sma200": dist(200),
        "atr14": _num(atr),
        "atr14_pct": _num(atr / c) if atr and c else None,
        "rsi14": _num(last(ind.rsi(close, 14)), 1) if len(close) > 14 else None,
        "volume_vs_20d_avg": _num(float(volume.iloc[-1]) / avg_volume, 2) if avg_volume else None,
        "high_20d": _num(float(high.iloc[-20:].max())),
        "low_20d": _num(float(low.iloc[-20:].min())),
    }


class ContextBuilder:
    def __init__(
        self,
        s: Session,
        config: TradingConfig,
        calendar: TradingCalendar,
        *,
        mode: str,
        strategy_name: str,
    ):
        self.s = s
        self.config = config
        self.calendar = calendar
        self.mode = mode
        self.strategy = strategy_name

    def build(self, as_of: datetime, max_candidates: int) -> BuiltContext:
        session = self.calendar.last_completed_session(as_of)
        trades = self._open_trades(as_of)
        held = {t.symbol: t for t in trades}
        scanner_run, candidates = self._candidates(as_of, session, max_candidates)
        symbols = list(dict.fromkeys([c.symbol for c in candidates] + list(held)))
        by_symbol = {c.symbol: c for c in candidates}
        frames = self._frames(symbols, as_of)
        facts: dict[str, SymbolFacts] = {}
        rows: dict[str, Any] = {}
        for symbol in symbols:
            frame = frames.get(symbol)
            stats = bar_stats(frame) if frame is not None else {"bars": 0}
            sma20 = (
                last(ind.sma(frame["close"].astype(float), 20))
                if frame is not None and len(frame) >= 20
                else None
            )
            trade = held.get(symbol)
            facts[symbol] = SymbolFacts(
                close=stats.get("close"),
                atr=stats.get("atr14"),
                sma20=sma20,
                held_by=(trade.strategy or "unknown") if trade is not None else None,
            )
            cand = by_symbol.get(symbol)
            rows[symbol] = {
                "held_by": facts[symbol].held_by,
                "daily": stats,
                "scanner": self._scanner_row(cand),
                "forecast": _compact(cand.forecast) if cand is not None and cand.forecast else None,
                "other_strategies": self._signals(symbol, as_of),
                "news": self._news(symbol, as_of),
            }
        payload = {
            "as_of": as_of.isoformat(),
            "data_session": session.isoformat(),
            "decide_for_session": self.calendar.next_session(session).isoformat(),
            "account": self._account(as_of),
            "positions": [self._position(t, frames.get(t.symbol), session) for t in trades],
            "regime": self._regime(as_of),
            "scanner_run": {
                "id": scanner_run.id,
                "as_of": scanner_run.as_of.isoformat(),
                "status": scanner_run.status,
            }
            if scanner_run is not None
            else None,
            "candidates": rows,
            "your_recent_decisions": self._history(as_of),
        }
        return BuiltContext(payload=payload, facts=facts)

    # -- pieces ------------------------------------------------------------------------

    def _open_trades(self, as_of: datetime) -> list[Trade]:
        return list(
            self.s.scalars(
                select(Trade)
                .where(
                    Trade.mode == self.mode,
                    Trade.direction == "long",
                    Trade.entry_at <= as_of,
                    or_(Trade.closed_at.is_(None), Trade.closed_at > as_of),
                )
                .order_by(Trade.entry_at, Trade.id)
            )
        )

    def _candidates(
        self, as_of: datetime, session: date, limit: int
    ) -> tuple[ScannerRun | None, list[ScannerCandidate]]:
        """The latest finished scan of ``session`` made by ``as_of`` (never an older
        session's scan: stale picks are worse than none)."""
        run = self.s.scalar(
            select(ScannerRun)
            .where(
                ScannerRun.as_of <= as_of,
                ScannerRun.session_date == session,
                ScannerRun.status.in_(("succeeded", "partial")),
            )
            .order_by(ScannerRun.as_of.desc(), ScannerRun.id.desc())
            .limit(1)
        )
        if run is None:
            return None, []
        return run, list(
            self.s.scalars(
                select(ScannerCandidate)
                .where(ScannerCandidate.run_id == run.id)
                .order_by(ScannerCandidate.rank)
                .limit(limit)
            )
        )

    def _frames(self, symbols: Sequence[str], as_of: datetime) -> dict[str, pd.DataFrame]:
        out: dict[str, pd.DataFrame] = {}
        instruments, bars = InstrumentRepository(self.s), BarRepository(self.s)
        for symbol in symbols:
            inst = instruments.get(symbol)
            if inst is None:
                continue
            frame = bars.get_frame(
                inst.id,
                self.config.data.default_timeframe,
                self.config.data.bar_adjustment,
                as_of=as_of,
                limit=BARS,
            )
            if len(frame):
                out[symbol] = frame
        return out

    @staticmethod
    def _scanner_row(cand: ScannerCandidate | None) -> dict[str, Any] | None:
        if cand is None:
            return None
        indicators = cand.indicators or {}
        return {
            "rank": cand.rank,
            "score": _num(cand.score, 2),
            "setup": cand.strategy,
            "score_components": _compact(indicators.get("components")),
            "risk_reward": _num(cand.risk_reward, 2),
            "flags": list(cand.flags or [])[:8],
            "reason": (cand.reason or "")[:300],
        }

    def _signals(self, symbol: str, as_of: datetime) -> list[dict[str, Any]]:
        rows = self.s.execute(
            select(SignalRecord)
            .join(Instrument, Instrument.id == SignalRecord.instrument_id)
            .where(
                Instrument.symbol == symbol,
                SignalRecord.strategy != self.strategy,
                SignalRecord.as_of <= as_of,
                SignalRecord.as_of > as_of - SIGNAL_LOOKBACK,
            )
            .order_by(SignalRecord.as_of.desc(), SignalRecord.id.desc())
        ).scalars()
        latest: dict[str, dict[str, Any]] = {}
        for sig in rows:
            if sig.strategy in latest:
                continue
            latest[sig.strategy] = {
                "strategy": sig.strategy,
                "action": sig.action,
                "confidence": _num(sig.confidence, 2),
                "as_of": sig.as_of.isoformat(),
                "reason": (sig.reason or "")[:200],
            }
        return list(latest.values())

    def _news(self, symbol: str, as_of: datetime) -> list[dict[str, Any]]:
        articles = self.s.scalars(
            select(NewsArticle)
            .join(NewsArticleSymbol, NewsArticleSymbol.article_id == NewsArticle.id)
            .where(NewsArticleSymbol.symbol == symbol, NewsArticle.available_at <= as_of)
            .order_by(NewsArticle.published_at.desc(), NewsArticle.id.desc())
            .limit(NEWS_PER_SYMBOL)
        )
        out = []
        for a in articles:
            score = LEXICON.score(article_text(a.headline, a.summary))
            out.append(
                {
                    "published_at": a.published_at.isoformat(),
                    "headline": a.headline[:200],
                    "source": a.source,
                    "sentiment": score.label,
                    "sentiment_score": _num(score.score, 3),
                }
            )
        return out

    def _account(self, as_of: datetime) -> dict[str, Any] | None:
        snap = self.s.scalar(
            select(AccountSnapshot)
            .where(AccountSnapshot.mode == self.mode, AccountSnapshot.ts <= as_of)
            .order_by(AccountSnapshot.ts.desc(), AccountSnapshot.id.desc())
            .limit(1)
        )
        if snap is None:
            return None
        drawdown = _num(snap.equity / snap.peak_equity - 1) if snap.peak_equity else None
        return {
            "as_of": snap.ts.isoformat(),
            "equity": _num(snap.equity, 2),
            "cash": _num(snap.cash, 2),
            "buying_power": _num(snap.buying_power, 2),
            "gross_exposure": _num(snap.gross_exposure, 2),
            "open_positions": snap.positions,
            "drawdown_from_peak": drawdown,
            "halt": snap.halt_triggered,
        }

    def _position(self, t: Trade, frame: pd.DataFrame | None, session: date) -> dict[str, Any]:
        close = float(frame["close"].iloc[-1]) if frame is not None and len(frame) else None
        entry_day = self.calendar.local_date(t.entry_at)
        unrealized = (close - t.entry_price) * t.qty if close is not None else None
        return {
            "symbol": t.symbol,
            "held_by": t.strategy or "unknown",
            "qty": t.qty,
            "entry_price": _num(t.entry_price),
            "stop": _num(t.trailing_stop or t.stop_price),
            "target": _num(t.target_price),
            "entry_date": entry_day.isoformat(),
            "days_held": self.calendar.sessions_between(entry_day, session),
            "last_close": _num(close),
            "unrealized_pnl": _num(unrealized, 2),
            "unrealized_pct": _num(close / t.entry_price - 1) if close and t.entry_price else None,
        }

    def _regime(self, as_of: datetime) -> dict[str, Any] | None:
        row = self.s.scalar(
            select(MarketRegimeRecord)
            .where(MarketRegimeRecord.as_of <= as_of)
            .order_by(MarketRegimeRecord.as_of.desc(), MarketRegimeRecord.id.desc())
            .limit(1)
        )
        if row is None:
            return None
        return {
            "session_date": row.session_date.isoformat(),
            "label": row.regime,
            "score": _num(row.score, 3),
            "components": _compact(row.components),
            "policy": _compact(row.policy),
            "reasons": list(row.reasons or [])[:6],
        }

    def _history(self, as_of: datetime) -> list[dict[str, Any]]:
        calls = self.s.scalars(
            select(ClaudeTraderCall)
            .where(
                ClaudeTraderCall.mode == self.mode,
                ClaudeTraderCall.status == "ok",
                ClaudeTraderCall.as_of < as_of,
            )
            .order_by(ClaudeTraderCall.as_of.desc(), ClaudeTraderCall.id.desc())
            .limit(HISTORY)
        )
        out: list[dict[str, Any]] = []
        for call in calls:
            for d in call.decisions or []:
                if d.get("action") == "HOLD":
                    continue
                out.append(
                    {
                        "for_session": call.for_session.isoformat(),
                        "symbol": d.get("symbol"),
                        "action": d.get("action"),
                        "confidence": d.get("confidence"),
                        "reason": str(d.get("reason") or "")[:160],
                        "outcome": self._outcome(call, d, as_of),
                    }
                )
                if len(out) >= HISTORY:
                    return out
        return out

    def _outcome(self, call: ClaudeTraderCall, d: Mapping[str, Any], as_of: datetime) -> str:
        symbol = d.get("symbol")
        q = select(Trade).where(
            Trade.mode == self.mode, Trade.strategy == self.strategy, Trade.symbol == symbol
        )
        if d.get("action") == "BUY":
            trade = self.s.scalar(
                q.where(Trade.entry_at > call.as_of, Trade.entry_at <= as_of)
                .order_by(Trade.entry_at)
                .limit(1)
            )
            if trade is None:
                return "no position opened (not triggered, skipped or rejected by the risk engine)"
            if trade.closed_at is not None and trade.closed_at <= as_of:
                pnl = trade.realized_pnl
                result = "win" if pnl and pnl > 0 else "loss" if pnl and pnl < 0 else "flat"
                return (
                    f"closed ({trade.exit_reason}): {result}, realized P&L "
                    f"{pnl if pnl is not None else 'unknown'}"
                )
            return "still open"
        trade = self.s.scalar(
            q.where(Trade.entry_at <= call.as_of).order_by(Trade.entry_at.desc()).limit(1)
        )
        if trade is not None and trade.closed_at is not None and trade.closed_at <= as_of:
            return f"position closed ({trade.exit_reason}), realized P&L {trade.realized_pnl}"
        return "position not closed yet"
