"""The scanner: screen the universe, find long setups, attach forecasts, rank,
store every run and its candidates, and log the model predictions it used.

Everything is computed from stored data available at ``as_of`` (completed
daily bars only). A symbol without the data a quantity needs gets ``None`` for
that quantity, never an estimate; a symbol without bars is not ranked.
"""

from __future__ import annotations

import base64
import hashlib
import json
import math
import uuid
import zlib
from collections import Counter
from collections.abc import Sequence
from dataclasses import asdict, replace
from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from backend.core.calendar import TradingCalendar
from backend.core.clock import Clock, ensure_utc
from backend.core.config import LoadedTradingConfig, ScannerConfig, normalize_symbol
from backend.core.enums import SignalAction, Timeframe
from backend.core.errors import LockNotAcquiredError
from backend.core.events import EventKind, safe_emit
from backend.core.logging import get_logger, redact
from backend.core.provenance import json_document, json_safe
from backend.data.history import load_daily
from backend.database.models import (
    DetectedEvent,
    EarningsEvent,
    Instrument,
    MLModel,
    NewsArticle,
    NewsArticleSymbol,
    PredictionLog,
    ScannerCandidate,
    ScannerEvaluation,
    ScannerRun,
    ScannerSettings,
)
from backend.database.repositories.system import AuditRepository
from backend.database.session import Database
from backend.scanner.analysis import chart, quality_checks, snapshot
from backend.scanner.eligibility import Listing, screen
from backend.scanner.ranking import PRIORITY_STRATEGIES, SCORING_VERSION, Candidate, score
from backend.scanner.risk import preview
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
            "created_at": row.created_at,
            "finished_at": row.finished_at,
            "duration_seconds": (row.finished_at - row.created_at).total_seconds()
            if row.finished_at
            else None,
            "audit": row.audit,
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
            "scoring": c.indicators.get("scoring", {}),
            "risk": c.indicators.get("risk", {}),
            "signals": c.indicators.get("signals", []),
            "chart": c.indicators.get("chart", []),
            "analysis": c.indicators.get("analysis", {}),
            "status": "review_only"
            if c.indicators.get("risk", {}).get("eligible")
            else "ineligible",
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
        universe_service: Any = None,
        events: Any = None,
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
        self.universe_service = universe_service
        self.events = events

    def get_config(self) -> ScannerConfig:
        with self.db.session() as s:
            row = s.scalar(select(ScannerSettings).order_by(ScannerSettings.id.desc()).limit(1))
            return ScannerConfig.model_validate(row.config) if row else self.cfg

    def configure(self, config: ScannerConfig, actor: str) -> dict[str, Any]:
        with self.db.session() as s:
            s.add(
                ScannerSettings(
                    config=config.model_dump(mode="json"), actor=actor, created_at=self.clock.now()
                )
            )
            AuditRepository(s).record(
                actor,
                "scanner.configured",
                self.clock.now(),
                details={"config": config.model_dump(mode="json")},
            )
        return config.model_dump(mode="json")

    # -- inputs ------------------------------------------------------------------------

    def universe(self, cfg: ScannerConfig | None = None) -> tuple[list[str], dict[str, Listing]]:
        cfg = cfg or self.get_config()
        u = self.config.universe
        excluded = {*u.market_indexes, *u.sector_etfs, u.benchmark}
        listings: dict[str, Listing] = {}
        with self.db.session() as s:
            rows = list(
                s.scalars(
                    select(Instrument)
                    .where(Instrument.is_active.is_(True))
                    .order_by(Instrument.symbol)
                    .limit(cfg.max_universe)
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
        symbols = sorted(listings)[: cfg.max_universe]
        return symbols, listings

    def _earnings(self, symbols: Sequence[str], after: date, as_of: datetime) -> dict[str, date]:
        with self.db.session() as s:
            rows = s.execute(
                select(Instrument.symbol, EarningsEvent.report_date)
                .join(Instrument, Instrument.id == EarningsEvent.instrument_id)
                .where(
                    Instrument.symbol.in_(list(symbols)),
                    EarningsEvent.report_date >= after,
                    EarningsEvent.ingested_at <= as_of,
                    EarningsEvent.updated_at <= as_of,
                )
                .order_by(EarningsEvent.report_date)
            ).all()
        out: dict[str, date] = {}
        for sym, d in rows:
            out.setdefault(sym, d)
        return out

    def _spread(self, symbol: str, as_of: datetime) -> float | None:
        if self.market_data is None or abs((self.clock.now() - as_of).total_seconds()) > 60:
            return None
        try:
            q = self.market_data.latest_quote(symbol)
        except Exception as exc:
            log.info(
                "no quote for spread check", extra={"symbol": symbol, "error": redact(str(exc))}
            )
            return None
        if not q.usable or q.is_stale or q.quote.ts > as_of:
            return None
        bid, ask = q.quote.bid, q.quote.ask
        if not bid or not ask or bid <= 0 or ask < bid:
            return None
        return (ask - bid) / ((ask + bid) / 2)

    # -- run ---------------------------------------------------------------------------

    def run(
        self, as_of: datetime | None = None, triggered_by: str = "system", *, rerun: bool = False
    ) -> dict[str, Any]:
        live_snapshot = as_of is None
        as_of = ensure_utc(as_of or self.clock.now())
        if as_of > self.clock.now():
            raise ValueError("as_of must not be in the future")
        last_session = self.calendar.last_completed_session(as_of)
        now = self.clock.now()
        cfg = self.get_config()
        claim = f"{last_session}:{uuid.uuid4().hex}" if rerun else str(last_session)
        with self.db.session() as s:
            existing = s.scalar(select(ScannerRun.id).where(ScannerRun.claim_key == claim))
        if existing is not None:
            return self.get(existing)
        try:
            with self.db.session() as s:
                row = ScannerRun(
                    as_of=as_of,
                    session_date=last_session,
                    status="running",
                    triggered_by=triggered_by,
                    config_sha256=self.trading.sha256,
                    created_at=now,
                    claim_key=claim,
                    audit={
                        "scanner_config": cfg.model_dump(mode="json"),
                        "trading_config": self.config.model_dump(mode="json"),
                        "scoring_version": SCORING_VERSION,
                        "strategy_versions": {
                            st.name: {
                                "version": st.version,
                                "params_hash": st.params_hash,
                                "params": st.params.model_dump(mode="json"),
                            }
                            for st in self.strategies
                        },
                    },
                )
                s.add(row)
                s.flush()
                run_id = row.id
        except IntegrityError as exc:
            with self.db.session() as s:
                existing = s.scalar(select(ScannerRun.id).where(ScannerRun.claim_key == claim))
            if existing is not None:
                return self.get(existing)
            raise LockNotAcquiredError("a scan is already running for this session") from exc
        try:
            summary = self._run(run_id, as_of, last_session, cfg, live_snapshot=live_snapshot)
        except Exception as exc:
            log.exception("scanner run failed")
            with self.db.session() as s:
                row = s.get(ScannerRun, run_id)
                row.status = "failed"
                row.error = redact(f"{type(exc).__name__}: {exc}")[:2000]
                row.finished_at = self.clock.now()
            safe_emit(
                self.events,
                EventKind.SCANNER_FAILURE,
                "Daily scanner failed",
                f"Scan {run_id} failed: {redact(str(exc))}",
                dedup_key=f"scanner-failed:{last_session}",
                dedup_forever=True,
            )
            raise
        safe_emit(
            self.events,
            EventKind.SCANNER_COMPLETED
            if summary["status"] in {"succeeded", "partial"}
            else EventKind.SCANNER_FAILURE,
            f"Daily scanner {summary['status']}",
            f"{summary['candidate_count']} candidates for review; "
            f"{summary['eligible_count']} eligible of {summary['universe_size']} evaluated. "
            "Analysis only; no orders placed.",
            details={"run_id": run_id, "status": summary["status"]},
            dedup_key=f"scanner-completed:{last_session}:{summary['status']}",
            dedup_forever=True,
        )
        self._notify(summary)
        return summary

    def _run(
        self,
        run_id: int,
        as_of: datetime,
        last_session: date,
        cfg: ScannerConfig,
        *,
        live_snapshot: bool,
    ) -> dict[str, Any]:
        request_counts = getattr(self.universe_service, "request_counts", None)
        requests_before = request_counts() if request_counts else {}
        symbols, listings = self.universe(cfg)
        scope: dict[str, Any] = {
            "scope": "stored",
            "complete": True,
            "warnings": ["Stored instrument universe; not provider-wide US market coverage."],
            "assets": {},
        }
        if self.universe_service is not None:
            scope = self.universe_service.prepare(as_of, cfg)
            excluded = {
                *self.config.universe.market_indexes,
                *self.config.universe.sector_etfs,
                self.config.universe.benchmark,
            }
            symbols = [sym for sym in scope["symbols"] if sym not in excluded]
            for sym in symbols:
                facts = scope.get("assets", {}).get(sym, {})
                base = listings.get(sym, Listing(sym))
                listings[sym] = replace(
                    base, **{k: v for k, v in facts.items() if k in asdict(base) and k != "symbol"}
                )
        elif cfg.universe_source == "provider":
            raise ValueError("provider universe service is unavailable")
        if live_snapshot:
            # Facts fetched during preparation are known at the decision, not at job start.
            as_of = self.clock.now()
            if self.calendar.last_completed_session(as_of) != last_session:
                raise ValueError("scan crossed a completed-session boundary; explicitly rerun")
        benchmark = self.config.universe.benchmark
        limit = max(
            cfg.min_history_sessions + 5,
            max((s.lookback_bars for s in self.strategies), default=0),
        )
        with self.db.session() as s:
            hist = load_daily(s, self.config, [*symbols, benchmark], as_of, limit)
        # Defense in depth: no incomplete bars even if a database was imported manually.
        for sym, frame in list(hist.frames.items()):
            hist.frames[sym] = frame[
                [
                    self.calendar.bar_available_at(ts.to_pydatetime(), Timeframe.DAY_1) <= as_of
                    and self.calendar.local_date(ts.to_pydatetime()) <= last_session
                    for ts in frame.index
                ]
            ]
        start = last_session
        for _ in range(cfg.min_history_sessions - 1):
            start = self.calendar.previous_session(start)
        expected = self.calendar.sessions(start, last_session)
        next_session = self.calendar.next_session(last_session)
        earnings = self._earnings(symbols, next_session, as_of)

        exclusions: Counter[str] = Counter()
        eligible: dict[str, Any] = {}
        evaluations: dict[str, dict[str, Any]] = {}
        errors: list[str] = []
        indicator_snaps: dict[str, dict[str, Any]] = {}
        for sym in symbols:
            frame = hist.frames.get(sym)
            e_date = earnings.get(sym)
            to_earnings = (
                len(self.calendar.sessions(next_session, e_date))
                if e_date and e_date >= next_session
                else (-1 if e_date else None)
            )
            result = screen(
                listings[sym],
                frame if frame is not None else _empty(),
                cfg.model_copy(update={"unknown_spread": "allow_flagged"}),
                expected_sessions=expected,
                last_session=last_session,
                sessions_to_earnings=to_earnings,
            )
            if result.eligible:
                spread = self._spread(sym, as_of)
                result = screen(
                    listings[sym],
                    frame,
                    cfg,
                    expected_sessions=expected,
                    last_session=last_session,
                    sessions_to_earnings=to_earnings,
                    spread_pct=spread,
                )
            evaluation = {
                "listing": asdict(listings[sym]),
                "reasons": list(result.reasons),
                "flags": list(result.flags),
                "metrics": result.metrics,
                "earnings_date": e_date.isoformat() if e_date else None,
                "status": "eligible" if result.eligible else "excluded",
                "signals": [],
                "input_bars": _compressed_bars(frame),
            }
            evaluations[sym] = evaluation
            if not result.eligible:
                exclusions.update(result.reasons)
                continue
            try:
                indicator_snaps[sym] = snapshot(frame, hist.closes(benchmark))
            except (ValueError, KeyError, IndexError) as exc:
                evaluation["reasons"].append("invalid_technical_data")
                evaluation["status"] = "excluded"
                exclusions["invalid_technical_data"] += 1
                errors.append(f"{sym}: {exc}")
                continue
            evaluation["indicators"] = indicator_snaps[sym]
            eligible[sym] = (result, e_date, to_earnings)

        regime_action = self.regime.current_action(as_of) if self.regime is not None else None
        candidates: list[Candidate] = []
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
                for sym, error in out.errors.items():
                    errors.append(f"{sym}/{strategy.name}: {error}")
                    evaluations[sym]["reasons"].append("strategy_error")
                for sig in out.signals:
                    checks = quality_checks(sig.strategy, indicator_snaps[sig.symbol])
                    qualified = sig.action is SignalAction.BUY and all(c["passed"] for c in checks)
                    signal = {
                        "strategy": sig.strategy,
                        "version": sig.strategy_version,
                        "action": sig.action.value,
                        "reason": sig.reason,
                        "entry": sig.entry,
                        "stop": sig.stop,
                        "target": sig.target,
                        "indicators": dict(sig.indicators),
                        "quality_checks": checks,
                        "qualified": qualified,
                    }
                    evaluations[sig.symbol]["signals"].append(signal)
                    if sig.action is not SignalAction.BUY:
                        continue
                    if not qualified:
                        continue
                    cand = Candidate(
                        symbol=sig.symbol,
                        strategy=sig.strategy,
                        confidence=sig.confidence,
                        reward_risk=float(sig.risk_reward or 0.0),
                        entry=float(sig.entry),
                        stop=float(sig.stop),
                        target=float(sig.target),
                        reason=sig.reason,
                        metrics=indicator_snaps[sig.symbol],
                    )
                    prev = best.get(sig.symbol)
                    setups = [*(prev.all_setups if prev else []), sig.strategy]
                    if prev is None or cand.reward_risk > prev.reward_risk:
                        best[sig.symbol] = cand
                    best[sig.symbol].all_setups = setups
            for sym, cand in best.items():
                vol = hist.frames[sym]["volume"].astype(float)
                cand.relative_strength = cand.metrics["relative_strength_63"]
                if len(vol) > 21 and vol.iloc[-21:-1].mean() > 0:
                    cand.volume_ratio = float(vol.iloc[-1] / vol.iloc[-21:-1].mean())
                if self.ai is not None:
                    try:
                        cand.forecast = self.ai.forecast(sym, as_of)
                    except Exception as exc:
                        log.info("no forecast", extra={"symbol": sym, "error": redact(str(exc))})
                        evaluations[sym]["flags"].append("prediction_failed")
                cand.signals = evaluations[sym]["signals"]
                result = eligible[sym][0]
                cand.risk = preview(
                    sym,
                    cand.entry,
                    cand.stop,
                    cand.target,
                    result.metrics,
                    cfg,
                    self.config.risk,
                    as_of,
                    self.calendar,
                    regime_action,
                    self.trading.sha256,
                )
                evaluations[sym]["risk"] = cand.risk
                cand.regime_suitability = (
                    regime_action.get("exposure_multiplier", 0) if regime_action else 0
                )
                adv = result.metrics.get("avg_dollar_volume", 0)
                cand.execution_quality = min(1, adv / 100_000_000) * (
                    1
                    - min(
                        1,
                        (result.metrics.get("spread_pct") or cfg.max_spread_pct)
                        / cfg.max_spread_pct,
                    )
                    / 2
                )
                candidates.append(cand)

        ranked = score(candidates, cfg.weights)
        top: list[Candidate] = []
        for cand in ranked:
            ev = evaluations[cand.symbol]
            ev.update(
                score=cand.score,
                scoring=cand.scoring_explanation,
                forecast=cand.forecast or {},
                secondary_strategies=cand.all_setups,
                candidate_input={
                    key: getattr(cand, key)
                    for key in (
                        "symbol",
                        "strategy",
                        "confidence",
                        "reward_risk",
                        "entry",
                        "stop",
                        "target",
                        "reason",
                        "relative_strength",
                        "volume_ratio",
                        "forecast",
                        "metrics",
                        "risk",
                        "signals",
                        "regime_suitability",
                        "execution_quality",
                        "all_setups",
                    )
                },
            )
            if not cand.risk["eligible"]:
                ev["status"] = "risk_rejected"
                ev["reasons"].extend(cand.risk["reasons"])
                exclusions["risk_rejected"] += 1
            elif cand.score < cfg.min_score:
                ev["status"] = "quality_rejected"
                ev["reasons"].append("score_below_minimum")
                exclusions["score_below_minimum"] += 1
            else:
                ev["status"] = "qualified"
                if len(top) < cfg.top_n:
                    top.append(cand)

        with self.db.session() as s:
            event_rows = list(
                s.scalars(
                    select(DetectedEvent)
                    .where(
                        DetectedEvent.symbol.in_(symbols),
                        DetectedEvent.available_at <= as_of,
                        DetectedEvent.available_at >= as_of - timedelta(days=10),
                        DetectedEvent.created_at <= as_of,
                    )
                    .order_by(DetectedEvent.available_at, DetectedEvent.id)
                )
            )
            event_map: dict[str, list[dict[str, Any]]] = {}
            for event in event_rows:
                event_map.setdefault(event.symbol, []).append(
                    {
                        "type": event.event_type,
                        "title": event.title,
                        "date": event.occurred_at.isoformat(),
                        "source": event.source,
                    }
                )
            for article, sym in s.execute(
                select(NewsArticle, NewsArticleSymbol.symbol)
                .join(NewsArticleSymbol, NewsArticleSymbol.article_id == NewsArticle.id)
                .where(
                    NewsArticleSymbol.symbol.in_(symbols),
                    NewsArticle.available_at <= as_of,
                    NewsArticle.ingested_at <= as_of,
                    NewsArticle.published_at >= as_of - timedelta(days=7),
                )
                .order_by(NewsArticle.published_at, NewsArticle.id)
            ):
                event_map.setdefault(sym, []).append(
                    {
                        "type": "news",
                        "title": article.headline,
                        "date": article.published_at.isoformat(),
                        "source": article.provider,
                    }
                )
            for sym, day, provider in s.execute(
                select(Instrument.symbol, EarningsEvent.report_date, EarningsEvent.provider)
                .join(Instrument, EarningsEvent.instrument_id == Instrument.id)
                .where(
                    Instrument.symbol.in_(symbols),
                    EarningsEvent.ingested_at <= as_of,
                    EarningsEvent.updated_at <= as_of,
                    EarningsEvent.report_date >= last_session - timedelta(days=10),
                    EarningsEvent.report_date <= last_session,
                )
                .order_by(EarningsEvent.report_date)
            ):
                event_map.setdefault(sym, []).append(
                    {
                        "type": "recent_earnings",
                        "date": day.isoformat(),
                        "source": provider,
                        "title": "Recent earnings announcement; post-earnings gap risk",
                    }
                )
            for rank, cand in enumerate(top, start=1):
                result, e_date, to_earnings = eligible[cand.symbol]
                frame = hist.frames[cand.symbol]
                m = result.metrics
                flags = list(dict.fromkeys([*result.flags, *evaluations[cand.symbol]["flags"]]))
                if e_date is None:
                    flags.append("earnings_data_unavailable")
                if to_earnings is not None and 0 <= to_earnings <= cfg.earnings_warning_sessions:
                    flags.append("earnings_within_warning_window")
                flags.extend(
                    [
                        "dividend_calendar_unavailable",
                        "economic_event_calendar_unavailable",
                        "material_news_coverage_not_guaranteed",
                    ]
                )
                evaluations[cand.symbol]["status"] = "published"
                evaluations[cand.symbol]["rank"] = rank
                evaluations[cand.symbol]["flags"] = flags
                events = event_map.get(cand.symbol, [])
                evaluations[cand.symbol]["events"] = events
                analysis = _analysis(cand, regime_action)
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
                            {
                                "next_report_date": e_date,
                                "sessions_until": to_earnings,
                                "events": events,
                                "coverage": "stored_events_only",
                            }
                        ),
                        indicators=json_document(
                            {
                                **indicator_snaps.get(cand.symbol, {}),
                                "components": cand.components,
                                "scoring": cand.scoring_explanation,
                                "risk": cand.risk,
                                "signals": cand.signals,
                                "secondary_strategies": cand.all_setups,
                                "chart": chart(frame),
                                "analysis": analysis,
                            }
                        ),
                        forecast=json_document(cand.forecast or {}),
                        flags=flags,
                        reason=_reason(cand, regime_action),
                    )
                )
            row = s.get(ScannerRun, run_id)
            row.as_of = as_of
            data_codes = {
                "no_data",
                "stale_or_halted",
                "incomplete_data",
                "invalid_data",
                "invalid_technical_data",
            }
            data_failures = sum(
                bool(data_codes.intersection(ev["reasons"])) for ev in evaluations.values()
            )
            incomplete = bool(
                data_failures
                or errors
                or not scope["complete"]
                or cfg.universe_source != "provider"
            )
            row.status = (
                "failed"
                if not symbols or not any(len(hist.frames.get(sym, [])) for sym in symbols)
                else "partial"
                if incomplete
                else "succeeded"
            )
            row.universe_size = len(symbols)
            row.eligible_count = len(eligible)
            row.candidate_count = len(top)
            row.exclusions = dict(sorted(exclusions.items()))
            row.regime = regime_action["regime"] if regime_action else None
            row.synthetic_data = hist.synthetic
            row.finished_at = self.clock.now()
            statistics = {
                "evaluated": len(symbols),
                "excluded": sum(ev["status"] == "excluded" for ev in evaluations.values()),
                "insufficient_data": sum(
                    bool(
                        {
                            "no_data",
                            "insufficient_history",
                            "incomplete_data",
                            "invalid_data",
                            "invalid_technical_data",
                            "stale_or_halted",
                        }.intersection(ev["reasons"])
                    )
                    for ev in evaluations.values()
                ),
                "liquidity_rejected": sum(
                    "illiquid" in ev["reasons"] for ev in evaluations.values()
                ),
                "eligible_for_ranking": len(eligible),
                "qualified": sum(
                    ev["status"] in {"qualified", "published"} for ev in evaluations.values()
                ),
            }
            for ev in evaluations.values():
                if ev["status"] == "eligible":
                    ev["status"] = "no_setup"
                    ev["reasons"].append("no_strategy_qualified")
            inputs = {
                "evaluations": evaluations,
                "benchmark_bars": _bars_document(hist.frames.get(benchmark)),
                "config": row.audit["scanner_config"],
                "strategies": row.audit["strategy_versions"],
                "regime": regime_action,
            }
            fingerprint = hashlib.sha256(
                json.dumps(json_document(inputs), sort_keys=True, allow_nan=False).encode()
            ).hexdigest()
            row.audit = json_document(
                {
                    **row.audit,
                    "statistics": statistics,
                    "universe": {k: v for k, v in scope.items() if k != "assets"},
                    "providers": hist.providers,
                    "feed_types": hist.feed_types,
                    "provider_usage_basis": (
                        "process_http_counter_delta" if request_counts else "unavailable"
                    ),
                    "provider_requests": {
                        name: count - requests_before.get(name, 0)
                        for name, count in (request_counts() if request_counts else {}).items()
                    },
                    "data_timestamp": self.calendar.session(last_session).close,
                    "data_kind": "synthetic" if hist.synthetic else "historical_completed_daily",
                    "data_freshness": "incomplete" if data_failures else "completed_session",
                    "errors": errors,
                    "regime_snapshot": regime_action,
                    "benchmark_bars": inputs["benchmark_bars"],
                    "input_sha256": fingerprint,
                    "model_versions": _model_versions(s, candidates),
                }
            )
            if row.status == "failed":
                row.error = "No completed daily data available for the requested universe"
            for cand in candidates:
                self._log_predictions(s, cand, hist.frames[cand.symbol].index[-1].to_pydatetime())
            for sym, ev in evaluations.items():
                s.add(
                    ScannerEvaluation(
                        run_id=run_id, symbol=sym, status=ev["status"], snapshot=json_document(ev)
                    )
                )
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

    def runs(
        self,
        limit: int = 50,
        offset: int = 0,
        start: date | None = None,
        end: date | None = None,
        status: str | None = None,
    ) -> list[dict[str, Any]]:
        with self.db.session() as s:
            query = select(ScannerRun).order_by(ScannerRun.id.desc()).limit(limit).offset(offset)
            if start:
                query = query.where(ScannerRun.session_date >= start)
            if end:
                query = query.where(ScannerRun.session_date <= end)
            if status:
                query = query.where(ScannerRun.status == status)
            rows = s.scalars(query)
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
                .where(ScannerRun.status.in_(["succeeded", "partial"]))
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

    def symbol_history(
        self, symbol: str, limit: int = 100, run_id: int | None = None
    ) -> list[dict[str, Any]]:
        symbol = normalize_symbol(symbol)
        with self.db.session() as s:
            query = (
                select(ScannerCandidate, ScannerRun.session_date)
                .join(ScannerRun, ScannerRun.id == ScannerCandidate.run_id)
                .where(ScannerCandidate.symbol == symbol.upper())
                .order_by(ScannerRun.id.desc())
                .limit(limit)
            )
            if run_id is not None:
                query = query.where(ScannerRun.id <= run_id)
            rows = s.execute(query).all()
            return [
                {**candidate_dict(c), "run_id": c.run_id, "session_date": d.isoformat()}
                for c, d in rows
            ]

    def evaluations(
        self, run_id: int, limit: int = 100, offset: int = 0, status: str | None = None
    ) -> dict[str, Any]:
        with self.db.session() as s:
            q = select(ScannerEvaluation).where(ScannerEvaluation.run_id == run_id)
            if status:
                q = q.where(ScannerEvaluation.status == status)
            total = s.scalar(select(func.count()).select_from(q.subquery()))
            rows = s.scalars(q.order_by(ScannerEvaluation.symbol).limit(limit).offset(offset))
            return {
                "items": [
                    {
                        "symbol": r.symbol,
                        **{k: v for k, v in r.snapshot.items() if k != "input_bars"},
                    }
                    for r in rows
                ],
                "total": total,
                "limit": limit,
                "offset": offset,
            }

    def status(self) -> dict[str, Any]:
        now = self.clock.now()
        d = self.calendar.local_date(now)
        completed = self.calendar.last_completed_session(now)
        with self.db.session() as s:
            success = s.scalar(
                select(ScannerRun)
                .where(ScannerRun.status == "succeeded")
                .order_by(ScannerRun.id.desc())
                .limit(1)
            )
            latest = s.scalar(select(ScannerRun).order_by(ScannerRun.id.desc()).limit(1))
            return {
                "market_status": "open"
                if self.calendar.is_open(now)
                else "closed"
                if self.calendar.is_session(d)
                else "holiday_or_weekend",
                "last_completed_session": completed.isoformat(),
                "data_freshness": (
                    "unavailable"
                    if latest is None
                    else "stale"
                    if latest.session_date != completed
                    else (latest.audit or {}).get("data_freshness", "unavailable")
                ),
                "last_successful_scan": run_dict(success) if success else None,
                "last_run": run_dict(latest) if latest else None,
                "analysis_only": True,
                "execution_enabled": False,
            }

    def recover(self, run_id: int, actor: str) -> dict[str, Any]:
        """Explicitly close an abandoned job, never silently steal an active run."""
        cfg = self.get_config()
        with self.db.session() as s:
            row = s.get(ScannerRun, run_id, with_for_update=True)
            if row is None:
                raise LookupError("scanner run not found")
            if row.status != "running":
                raise ValueError("only a running scan can be recovered")
            if self.clock.now() - row.created_at < timedelta(hours=cfg.abandoned_after_hours):
                raise ValueError("scan is not old enough to be considered abandoned")
            row.status = "failed"
            row.error = "Administrator marked interrupted scan abandoned; explicitly rerun"
            row.finished_at = self.clock.now()
            AuditRepository(s).record(
                actor, "scanner.recovered", self.clock.now(), details={"run_id": run_id}
            )
            return run_dict(row)

    def _notify(self, run: dict[str, Any]) -> None:
        audit = run.get("audit") or {}
        statistics = audit.get("statistics") or {}
        day = run["session_date"]
        if statistics.get("insufficient_data"):
            safe_emit(
                self.events,
                EventKind.MARKET_DATA_FAILURE,
                "Scanner data coverage incomplete",
                f"{statistics['insufficient_data']} securities had missing, stale or invalid data.",
                details={"run_id": run["id"]},
                dedup_key=f"scanner-data:{day}",
                dedup_forever=True,
            )
        if run["exclusions"].get("risk_rejected"):
            safe_emit(
                self.events,
                EventKind.SCANNER_RISK_FAILURE,
                "Scanner risk rejections",
                f"{run['exclusions']['risk_rejected']} setups rejected by reference-account risk.",
                dedup_key=f"scanner-risk:{day}",
                dedup_forever=True,
            )
        with self.db.session() as s:
            prior = s.scalar(
                select(ScannerRun.id)
                .where(
                    ScannerRun.id < run["id"],
                    ScannerRun.session_date < day,
                    ScannerRun.status.in_(["succeeded", "partial"]),
                )
                .order_by(ScannerRun.id.desc())
                .limit(1)
            )
        if prior is None:
            return
        previous = {c["symbol"]: c["rank"] for c in self.candidates(prior)}
        threshold = self.get_config().significant_rank_change
        changes = [
            f"{c['symbol']}: {previous[c['symbol']]} -> {c['rank']}"
            for c in run["candidates"]
            if c["symbol"] in previous and abs(previous[c["symbol"]] - c["rank"]) >= threshold
        ]
        if changes:
            safe_emit(
                self.events,
                EventKind.SCANNER_RANK_CHANGE,
                "Significant scanner ranking changes",
                "; ".join(changes),
                dedup_key=f"scanner-rank:{day}",
                dedup_forever=True,
            )

    def performance(self) -> dict[str, Any]:
        """Resolved model outcomes, never substitute score/rank for realized performance."""
        with self.db.session() as s:
            predictions = list(
                s.scalars(
                    select(PredictionLog)
                    .where(PredictionLog.evaluated_at.is_not(None))
                    .order_by(PredictionLog.id.desc())
                    .limit(10000)
                )
            )
        direction = [
            p
            for p in predictions
            if p.target == "direction" and p.calibrated and p.actual is not None
        ]
        brier = (
            sum((p.value - p.actual) ** 2 for p in direction) / len(direction)
            if direction
            else None
        )
        return {
            "model_accuracy": {
                "status": "available" if direction else "unavailable_no_resolved_predictions",
                "observations": len(direction),
                "brier_score": brier,
                "source": "resolved_prediction_logs",
                "maximum_observations": 10000,
            },
            "strategy_performance": {
                "status": "unavailable_no_executed_scanner_trades",
                "reason": "Scanner is analysis-only; candidate ranks are not realized returns.",
            },
        }

    def replay(self, run_id: int) -> dict[str, Any]:
        """Verify archived inputs, technicals and scores without contacting a provider."""
        import pandas as pd

        with self.db.session() as s:
            row = s.get(ScannerRun, run_id)
            if row is None:
                raise LookupError("scanner run not found")
            audit = row.audit
            evaluations = {
                r.symbol: r.snapshot
                for r in s.scalars(
                    select(ScannerEvaluation)
                    .where(ScannerEvaluation.run_id == run_id)
                    .order_by(ScannerEvaluation.symbol)
                )
            }
        inputs = {
            "evaluations": evaluations,
            "benchmark_bars": audit["benchmark_bars"],
            "config": audit["scanner_config"],
            "strategies": audit["strategy_versions"],
            "regime": audit["regime_snapshot"],
        }
        actual_hash = hashlib.sha256(
            json.dumps(inputs, sort_keys=True, allow_nan=False).encode()
        ).hexdigest()
        errors = [] if actual_hash == audit["input_sha256"] else ["input_fingerprint_mismatch"]

        def frame(records):
            f = pd.DataFrame(records)
            if len(f):
                f.index = pd.DatetimeIndex(pd.to_datetime(f.pop("ts"), utc=True), name="ts")
            return f

        benchmark = frame(audit["benchmark_bars"])
        for symbol, ev in evaluations.items():
            packed = ev["input_bars"]
            raw = zlib.decompress(base64.b64decode(packed["data"]))
            if hashlib.sha256(raw).hexdigest() != packed["sha256"]:
                errors.append(f"{symbol}:bar_fingerprint_mismatch")
                continue
            bars = frame(json.loads(raw))
            if "indicators" in ev:
                recomputed = snapshot(bars, benchmark["close"])
                if json_document(recomputed) != ev["indicators"]:
                    errors.append(f"{symbol}:indicator_mismatch")
            if "candidate_input" in ev:
                c = Candidate(**ev["candidate_input"])
                score([c], audit["scanner_config"]["weights"])
                if c.score != ev["score"] or c.scoring_explanation != ev["scoring"]:
                    errors.append(f"{symbol}:score_mismatch")
        return {
            "run_id": run_id,
            "verified": not errors,
            "errors": errors,
            "input_sha256": actual_hash,
            "symbols": len(evaluations),
            "scope": "archived_input_integrity_technical_and_objective_scoring",
            "limitations": "Does not retrain artifacts or assert historical universe coverage.",
        }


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
        f"Objective score {cand.score:.1f}/100: "
        + ", ".join(f"{key} {value:.2f} points" for key, value in c.items())
        + ". AI has no scoring weight."
    )
    if cand.probability_up is None:
        parts.append("No calibrated production model forecast is available for this symbol.")
    if regime is not None:
        parts.append(
            f"Regime {regime['regime']}: new entries "
            f"{'allowed' if regime['allow_new_entries'] else 'blocked'} by policy."
        )

    return " ".join(parts)


def _bars_document(frame: Any) -> list[dict[str, Any]]:
    if frame is None:
        return []
    return json_document(
        [
            {
                "ts": ts,
                **{
                    k: row[k]
                    for k in ("open", "high", "low", "close", "volume", "available_at")
                    if k in row
                },
            }
            for ts, row in frame.iterrows()
        ]
    )


def _model_versions(s: Any, candidates: list[Candidate]) -> list[dict[str, Any]]:
    ids = {
        model_id
        for c in candidates
        for h in (c.forecast or {}).get("horizons", [])
        for model_id in (h.get("model_ids") or {}).values()
    }
    return [
        {
            "id": m.id,
            "name": m.name,
            "version": m.version,
            "artifact_sha256": m.artifact_sha256,
            "validation_passed": m.validation_passed,
        }
        for m in s.scalars(select(MLModel).where(MLModel.id.in_(ids)).order_by(MLModel.id))
    ]


def _compressed_bars(frame: Any) -> dict[str, Any]:
    raw = json.dumps(_bars_document(frame), sort_keys=True, allow_nan=False).encode()
    return {
        "encoding": "base64_zlib_json",
        "sha256": hashlib.sha256(raw).hexdigest(),
        "data": base64.b64encode(zlib.compress(raw)).decode("ascii"),
    }


def _analysis(cand: Candidate, regime: dict[str, Any] | None) -> dict[str, Any]:
    horizons = (cand.forecast or {}).get("horizons", [])
    usable = [h for h in horizons if h.get("expected_return") is not None]
    narrative = (
        " ".join(
            f"The validated {h['horizon']}-session return model estimates "
            f"{h['expected_return']:+.2%}, not a guaranteed outcome."
            for h in usable
        )
        or None
    )
    return {
        "summary": _reason(cand, regime),
        "kind": "rule_based_with_model_outputs",
        "ai_summary": narrative,
        "ai_summary_status": "available" if narrative else "unavailable_no_validated_models",
        "generation_method": "deterministic_rendering_of_validated_model_predictions",
        "limitations": [
            "Technical explanation is rule-based. Model commentary renders numerical AI outputs; "
            "no language model or independent narrative validation is configured.",
            "Probabilities estimate positive return, not target-before-stop success.",
            "Predictions are estimates, not guaranteed returns or verified win rates.",
        ],
    }
