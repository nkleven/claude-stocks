"""The scanner: screen the universe, find long setups, attach forecasts, rank,
store every run and its candidates, and log the model predictions it used.

Everything is computed from stored data available at ``as_of`` (completed
daily bars only). A symbol without the data a quantity needs gets ``None`` for
that quantity, never an estimate; a symbol without bars is not ranked.
"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Sequence
from datetime import date, datetime
from typing import Any

from sqlalchemy import select

from backend.core.calendar import TradingCalendar
from backend.core.clock import Clock, ensure_utc
from backend.core.config import LoadedTradingConfig
from backend.core.enums import SignalAction, Timeframe
from backend.core.logging import get_logger, redact
from backend.core.provenance import json_document, json_safe
from backend.data.history import load_daily
from backend.database.models import (
    EarningsEvent,
    Instrument,
    MLModel,
    PredictionLog,
    ScannerCandidate,
    ScannerRun,
)
from backend.database.repositories.system import AuditRepository
from backend.database.session import Database
from backend.scanner.eligibility import Listing, screen
from backend.scanner.ranking import PRIORITY_STRATEGIES, Candidate, score
from backend.strategies.base import Strategy
from backend.strategies.context import MarketContext, SizingLimits

log = get_logger(__name__)


def run_dict(row: ScannerRun) -> dict[str, Any]:
    return json_safe(
        {
            "id": row.id,
            "as_of": row.as_of,
            "session_date": row.session_date,
            "status": row.status,
            "triggered_by": row.triggered_by,
            "universe_size": row.universe_size,
            "eligible_count": row.eligible_count,
            "candidate_count": row.candidate_count,
            "exclusions": row.exclusions,
            "regime": row.regime,
            "synthetic_data": row.synthetic_data,
            "error": row.error,
        }
    )


def candidate_dict(c: ScannerCandidate) -> dict[str, Any]:
    return json_safe(
        {
            "rank": c.rank,
            "symbol": c.symbol,
            "name": c.name,
            "price": c.price,
            "bar_ts": c.bar_ts,
            "strategy": c.strategy,
            "score": c.score,
            "horizon": c.horizon,
            "expected_return": c.expected_return,
            "probability_up": c.probability_up,
            "probability_kind": "calibrated" if c.probability_up is not None else "unavailable",
            "entry": c.entry,
            "stop": c.stop,
            "target": c.target,
            "risk_reward": c.risk_reward,
            "holding_sessions": c.holding_sessions,
            "relative_strength": c.relative_strength,
            "volume_ratio": c.volume_ratio,
            "liquidity": c.liquidity,
            "earnings": c.earnings,
            "indicators": c.indicators,
            "forecast": c.forecast,
            "flags": c.flags,
            "reason": c.reason,
        }
    )


class ScannerService:
    def __init__(
        self,
        db: Database,
        trading: LoadedTradingConfig,
        clock: Clock,
        calendar: TradingCalendar,
        strategies: Sequence[Strategy],
        ai: Any = None,
        regime: Any = None,
        market_data: Any = None,
    ):
        self.db = db
        self.trading = trading
        self.config = trading.config
        self.cfg = trading.config.scanner
        self.clock = clock
        self.calendar = calendar
        self.strategies = [s for s in strategies if s.name in PRIORITY_STRATEGIES]
        self.ai = ai
        self.regime = regime
        self.market_data = market_data

    # -- inputs ------------------------------------------------------------------------

    def universe(self) -> tuple[list[str], dict[str, Listing]]:
        u = self.config.universe
        excluded = {*u.market_indexes, *u.sector_etfs, u.benchmark}
        listings: dict[str, Listing] = {}
        with self.db.session() as s:
            rows = list(
                s.scalars(
                    select(Instrument)
                    .where(Instrument.is_active.is_(True))
                    .order_by(Instrument.symbol)
                    .limit(self.cfg.max_universe)
                )
            )
            known = {r.symbol: r for r in rows}
            for sym in u.symbols:
                if sym not in known:
                    inst = s.scalar(select(Instrument).where(Instrument.symbol == sym))
                    if inst is not None:
                        known[sym] = inst
        for sym, r in known.items():
            if sym in excluded:
                continue
            listings[sym] = Listing(
                symbol=sym,
                name=r.name,
                exchange=r.exchange,
                instrument_type=r.instrument_type,
                is_active=r.is_active,
                delisted=r.delisted_date is not None,
                sector=r.sector,
            )
        for sym in u.symbols:
            if sym not in known and sym not in excluded:
                listings[sym] = Listing(symbol=sym)  # no instrument row: no_data
        symbols = sorted(listings)[: self.cfg.max_universe]
        return symbols, listings

    def _earnings(self, symbols: Sequence[str], after: date) -> dict[str, date]:
        with self.db.session() as s:
            rows = s.execute(
                select(Instrument.symbol, EarningsEvent.report_date)
                .join(Instrument, Instrument.id == EarningsEvent.instrument_id)
                .where(Instrument.symbol.in_(list(symbols)), EarningsEvent.report_date >= after)
                .order_by(EarningsEvent.report_date)
            ).all()
        out: dict[str, date] = {}
        for sym, d in rows:
            out.setdefault(sym, d)
        return out

    def _spread(self, symbol: str) -> float | None:
        if self.market_data is None:
            return None
        try:
            q = self.market_data.latest_quote(symbol)
        except Exception as exc:
            log.info(
                "no quote for spread check", extra={"symbol": symbol, "error": redact(str(exc))}
            )
            return None
        if not q.usable or q.is_stale:
            return None
        bid, ask = q.quote.bid, q.quote.ask
        if not bid or not ask or bid <= 0 or ask < bid:
            return None
        return (ask - bid) / ((ask + bid) / 2)

    # -- run ---------------------------------------------------------------------------

    def run(self, as_of: datetime | None = None, triggered_by: str = "system") -> dict[str, Any]:
        as_of = ensure_utc(as_of or self.clock.now())
        last_session = self.calendar.last_completed_session(as_of)
        now = self.clock.now()
        with self.db.session() as s:
            row = ScannerRun(
                as_of=as_of,
                session_date=last_session,
                status="running",
                triggered_by=triggered_by,
                config_sha256=self.trading.sha256,
                created_at=now,
            )
            s.add(row)
            s.flush()
            run_id = row.id
        try:
            summary = self._run(run_id, as_of, last_session)
        except Exception as exc:
            log.exception("scanner run failed")
            with self.db.session() as s:
                row = s.get(ScannerRun, run_id)
                row.status = "failed"
                row.error = redact(f"{type(exc).__name__}: {exc}")[:2000]
                row.finished_at = self.clock.now()
            raise
        return summary

    def _run(self, run_id: int, as_of: datetime, last_session: date) -> dict[str, Any]:
        cfg = self.cfg
        symbols, listings = self.universe()
        benchmark = self.config.universe.benchmark
        limit = max(
            cfg.min_history_sessions + 5,
            max((s.lookback_bars for s in self.strategies), default=0),
        )
        with self.db.session() as s:
            hist = load_daily(s, self.config, [*symbols, benchmark], as_of, limit)
        start = last_session
        for _ in range(cfg.min_history_sessions - 1):
            start = self.calendar.previous_session(start)
        expected = self.calendar.sessions(start, last_session)
        next_session = self.calendar.next_session(last_session)
        earnings = self._earnings(symbols, next_session)

        exclusions: Counter[str] = Counter()
        eligible: dict[str, Any] = {}
        for sym in symbols:
            frame = hist.frames.get(sym)
            e_date = earnings.get(sym)
            to_earnings = len(self.calendar.sessions(next_session, e_date)) - 1 if e_date else None
            result = screen(
                listings[sym],
                frame if frame is not None else _empty(),
                cfg,
                expected_sessions=expected,
                last_session=last_session,
                sessions_to_earnings=to_earnings,
            )
            if not result.eligible:
                exclusions.update(result.reasons)
                continue
            eligible[sym] = (result, e_date, to_earnings)

        regime_action = self.regime.current_action(as_of) if self.regime is not None else None
        candidates: list[Candidate] = []
        indicator_snaps: dict[str, dict[str, Any]] = {}
        if eligible and self.strategies:
            risk = self.config.risk
            frames = {k: hist.frames[k] for k in [*eligible, benchmark] if k in hist.frames}
            ctx = MarketContext(
                as_of=as_of,
                timeframe=Timeframe.DAY_1,
                frames=frames,
                symbols=list(eligible),
                calendar=self.calendar,
                sizing=SizingLimits(risk.max_risk_per_trade_pct, risk.max_position_pct),
                quality=self.config.data.quality,
                benchmark=benchmark,
            )
            best: dict[str, Candidate] = {}
            for strategy in self.strategies:
                out = strategy.run(ctx)
                for sig in out.signals:
                    if sig.action is not SignalAction.BUY:
                        continue
                    indicator_snaps.setdefault(sig.symbol, {}).update(dict(sig.indicators))
                    cand = Candidate(
                        symbol=sig.symbol,
                        strategy=sig.strategy,
                        confidence=sig.confidence,
                        reward_risk=float(sig.risk_reward or 0.0),
                        entry=float(sig.entry),
                        stop=float(sig.stop),
                        target=float(sig.target),
                        reason=sig.reason,
                    )
                    prev = best.get(sig.symbol)
                    setups = [*(prev.all_setups if prev else []), sig.strategy]
                    if prev is None or (cand.confidence, cand.reward_risk) > (
                        prev.confidence,
                        prev.reward_risk,
                    ):
                        best[sig.symbol] = cand
                    best[sig.symbol].all_setups = setups
            bench = hist.closes(benchmark)
            for sym, cand in best.items():
                close = hist.closes(sym)
                vol = hist.frames[sym]["volume"].astype(float)
                if len(close) > 63 and len(bench) > 63:
                    cand.relative_strength = float(
                        close.iloc[-1] / close.iloc[-64] - bench.iloc[-1] / bench.iloc[-64]
                    )
                if len(vol) > 21 and vol.iloc[-21:-1].mean() > 0:
                    cand.volume_ratio = float(vol.iloc[-1] / vol.iloc[-21:-1].mean())
                if self.ai is not None:
                    try:
                        cand.forecast = self.ai.forecast(sym, as_of)
                    except Exception as exc:
                        log.info("no forecast", extra={"symbol": sym, "error": redact(str(exc))})
                candidates.append(cand)

        ranked = score(candidates)
        top: list[Candidate] = []
        for cand in ranked:
            if len(top) >= cfg.top_n:
                break
            spread = self._spread(cand.symbol)
            result = eligible[cand.symbol][0]
            if spread is not None:
                result.metrics["spread_pct"] = spread
                if "spread_unknown" in result.flags:
                    result.flags.remove("spread_unknown")
                if spread > cfg.max_spread_pct:
                    exclusions["spread_too_wide"] += 1
                    continue
            top.append(cand)

        with self.db.session() as s:
            for rank, cand in enumerate(top, start=1):
                result, e_date, to_earnings = eligible[cand.symbol]
                frame = hist.frames[cand.symbol]
                m = result.metrics
                s.add(
                    ScannerCandidate(
                        run_id=run_id,
                        rank=rank,
                        symbol=cand.symbol,
                        name=listings[cand.symbol].name,
                        price=float(frame["close"].iloc[-1]),
                        bar_ts=frame.index[-1].to_pydatetime(),
                        strategy=cand.strategy,
                        score=cand.score,
                        horizon=cand.horizon,
                        expected_return=cand.expected_return,
                        probability_up=cand.probability_up,
                        entry=cand.entry,
                        stop=cand.stop,
                        target=cand.target,
                        risk_reward=cand.reward_risk,
                        holding_sessions=cand.holding_sessions,
                        relative_strength=cand.relative_strength,
                        volume_ratio=cand.volume_ratio,
                        liquidity=json_document(
                            {
                                "avg_dollar_volume": m.get("avg_dollar_volume"),
                                "avg_volume": m.get("avg_volume"),
                                "spread_pct": m.get("spread_pct"),
                                "annual_volatility": m.get("annual_volatility"),
                                "assessment": _liquidity_label(m.get("avg_dollar_volume")),
                            }
                        ),
                        earnings=json_document(
                            {"next_report_date": e_date, "sessions_until": to_earnings}
                        ),
                        indicators=json_document(
                            {**indicator_snaps.get(cand.symbol, {}), "components": cand.components}
                        ),
                        forecast=json_document(cand.forecast or {}),
                        flags=list(result.flags),
                        reason=_reason(cand, regime_action),
                    )
                )
                self._log_predictions(s, cand, frame.index[-1].to_pydatetime())
            row = s.get(ScannerRun, run_id)
            row.status = "succeeded"
            row.universe_size = len(symbols)
            row.eligible_count = len(eligible)
            row.candidate_count = len(top)
            row.exclusions = dict(sorted(exclusions.items()))
            row.regime = regime_action["regime"] if regime_action else None
            row.synthetic_data = hist.synthetic
            row.finished_at = self.clock.now()
            AuditRepository(s).record(
                row.triggered_by,
                "scanner.completed",
                self.clock.now(),
                details={"run_id": run_id, "candidates": len(top), "eligible": len(eligible)},
            )
            s.flush()
            summary = run_dict(row)
        summary["candidates"] = self.candidates(run_id)
        if regime_action is not None:
            summary["regime_policy"] = regime_action
        return summary

    def _log_predictions(self, s: Any, cand: Candidate, bar_ts: datetime) -> None:
        """Record the production-model outputs the ranking used, for later evaluation."""
        fc = cand.forecast or {}
        session = self.calendar.local_date(bar_ts)
        for h in fc.get("horizons", []):
            horizon = int(h["horizon"])
            due = session
            for _ in range(horizon):
                due = self.calendar.next_session(due)
            values = {
                "direction": h.get("probability_up"),
                "adverse_move": h.get("probability_adverse"),
                "forward_return": math.log1p(h["expected_return"])
                if h.get("expected_return") is not None
                else None,
                "volatility": math.log(h["expected_volatility"] / math.sqrt(horizon))
                if h.get("expected_volatility")
                else None,
            }
            for target, model_id in (h.get("model_ids") or {}).items():
                value = values.get(target)
                if value is None or not math.isfinite(value):
                    continue
                exists = s.scalar(
                    select(PredictionLog.id).where(
                        PredictionLog.model_id == model_id,
                        PredictionLog.symbol == cand.symbol,
                        PredictionLog.bar_ts == bar_ts,
                    )
                )
                model = s.get(MLModel, model_id)
                if exists is not None or model is None:
                    continue
                s.add(
                    PredictionLog(
                        model_id=model_id,
                        model_name=model.name,
                        target=target,
                        kind=model.kind,
                        horizon=horizon,
                        symbol=cand.symbol,
                        bar_ts=bar_ts,
                        value=float(value),
                        calibrated=target in ("direction", "adverse_move"),
                        features=json_document(fc.get("features") or {}),
                        label_due=due,
                        created_at=self.clock.now(),
                    )
                )

    # -- reads ---------------------------------------------------------------------------

    def runs(self, limit: int = 50) -> list[dict[str, Any]]:
        with self.db.session() as s:
            rows = s.scalars(select(ScannerRun).order_by(ScannerRun.id.desc()).limit(limit))
            return [run_dict(r) for r in rows]

    def candidates(self, run_id: int) -> list[dict[str, Any]]:
        with self.db.session() as s:
            rows = s.scalars(
                select(ScannerCandidate)
                .where(ScannerCandidate.run_id == run_id)
                .order_by(ScannerCandidate.rank)
            )
            return [candidate_dict(c) for c in rows]

    def latest(self) -> dict[str, Any] | None:
        with self.db.session() as s:
            row = s.scalar(
                select(ScannerRun)
                .where(ScannerRun.status == "succeeded")
                .order_by(ScannerRun.id.desc())
            )
            if row is None:
                return None
            out = run_dict(row)
        out["candidates"] = self.candidates(out["id"])
        return out

    def get(self, run_id: int) -> dict[str, Any] | None:
        with self.db.session() as s:
            row = s.get(ScannerRun, run_id)
            if row is None:
                return None
            out = run_dict(row)
        out["candidates"] = self.candidates(run_id)
        return out

    def symbol_history(self, symbol: str, limit: int = 100) -> list[dict[str, Any]]:
        with self.db.session() as s:
            rows = s.execute(
                select(ScannerCandidate, ScannerRun.session_date)
                .join(ScannerRun, ScannerRun.id == ScannerCandidate.run_id)
                .where(ScannerCandidate.symbol == symbol.upper())
                .order_by(ScannerRun.id.desc())
                .limit(limit)
            ).all()
            return [{**candidate_dict(c), "session_date": d.isoformat()} for c, d in rows]


def _empty():
    import pandas as pd

    return pd.DataFrame(
        columns=["open", "high", "low", "close", "volume", "available_at"],
        index=pd.DatetimeIndex([], tz="UTC", name="ts"),
    )


def _liquidity_label(adv: float | None) -> str:
    if adv is None:
        return "unknown"
    if adv >= 500_000_000:
        return "very high"
    if adv >= 100_000_000:
        return "high"
    if adv >= 25_000_000:
        return "adequate"
    return "thin"


def _reason(cand: Candidate, regime: dict[str, Any] | None) -> str:
    parts = [cand.reason]
    if len(cand.all_setups) > 1:
        parts.append(f"Setups: {', '.join(sorted(set(cand.all_setups)))}.")
    c = cand.components
    parts.append(
        f"Score {cand.score:.1f}: setup {c.get('setup', 0):.2f}, AI {c.get('ai', 0):.2f}, "
        f"relative strength {c.get('relative_strength', 0):.2f}, volume {c.get('volume', 0):.2f}."
    )
    if cand.probability_up is None:
        parts.append("No calibrated production model forecast is available for this symbol.")
    if regime is not None:
        parts.append(
            f"Regime {regime['regime']}: new entries "
            f"{'allowed' if regime['allow_new_entries'] else 'blocked'} by policy."
        )

    return " ".join(parts)
