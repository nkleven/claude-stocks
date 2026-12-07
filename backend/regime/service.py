"""Computes, stores and serves the market regime from stored daily bars."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

from sqlalchemy import select

from backend.core.calendar import TradingCalendar
from backend.core.clock import Clock, ensure_utc
from backend.core.config import LoadedTradingConfig
from backend.core.logging import get_logger
from backend.core.provenance import json_safe
from backend.data.history import load_daily
from backend.database.models import MarketRegimeRecord
from backend.database.repositories.system import AuditRepository
from backend.database.session import Database
from backend.regime.engine import Regime, RegimeInputs, RegimeResult, evaluate, policy_for

log = get_logger(__name__)

LOOKBACK_BARS = 260


def regime_dict(row: MarketRegimeRecord) -> dict[str, Any]:
    return json_safe(
        {
            "session_date": row.session_date,
            "as_of": row.as_of,
            "regime": row.regime,
            "score": row.score,
            "components": row.components,
            "details": row.details,
            "reasons": row.reasons,
            "policy": row.policy,
            "synthetic_data": row.synthetic_data,
            "config_sha256": row.config_sha256,
        }
    )


class RegimeService:
    def __init__(
        self, db: Database, trading: LoadedTradingConfig, clock: Clock, calendar: TradingCalendar
    ):
        self.db = db
        self.trading = trading
        self.config = trading.config
        self.clock = clock
        self.calendar = calendar

    def compute(self, as_of: datetime | None = None) -> tuple[RegimeResult, dict[str, Any]]:
        """The regime from bars available at ``as_of`` (no storage)."""
        as_of = ensure_utc(as_of or self.clock.now())
        u = self.config.universe
        cfg = self.config.regime
        indexes = list(dict.fromkeys([cfg.primary_index, *u.market_indexes]))
        with self.db.session() as s:
            hist = load_daily(
                s, self.config, [*indexes, *u.symbols, *u.sector_etfs, "VIX"], as_of, LOOKBACK_BARS
            )
        expected = self.calendar.last_completed_session(as_of)
        stale = [
            symbol
            for symbol, frame in hist.frames.items()
            if not len(frame)
            or self.calendar.local_date(frame.index[-1].to_pydatetime()) != expected
        ]
        for symbol in stale:
            del hist.frames[symbol]
        result = evaluate(
            RegimeInputs(
                indexes={k: hist.closes(k) for k in indexes if k in hist.frames},
                universe={k: hist.closes(k) for k in u.symbols if k in hist.frames},
                sectors={k: hist.closes(k) for k in u.sector_etfs if k in hist.frames},
                primary=cfg.primary_index,
            ),
            cfg.weights,
        )
        action = policy_for(result.regime, cfg)
        vix = hist.closes("VIX")
        benchmark = hist.closes(cfg.primary_index)
        result.details["vix"] = float(vix.iloc[-1]) if len(vix) else None
        result.details["vix_status"] = "completed_daily" if len(vix) else "unavailable"
        result.details["stale_symbols"] = stale
        result.details["sector_relative_strength_20"] = {
            symbol: float(
                (close.iloc[-1] / close.iloc[-21]) / (benchmark.iloc[-1] / benchmark.iloc[-21]) - 1
            )
            for symbol in u.sector_etfs
            if len(close := hist.closes(symbol)) >= 21 and len(benchmark) >= 21
        }
        info = {
            "synthetic_data": hist.synthetic,
            "missing_symbols": hist.missing,
            "policy": {
                "allow_new_entries": action.allow_new_entries,
                "exposure_multiplier": action.exposure_multiplier,
                "exit_positions": action.exit_positions,
            },
        }
        return result, info

    def snapshot(self, as_of: datetime | None = None) -> dict[str, Any]:
        result, info = self.compute(as_of)
        return {**result.to_dict(), **info}

    def record(self, as_of: datetime | None = None, actor: str = "system") -> dict[str, Any]:
        """Compute and store the regime for the last completed session (idempotent)."""
        as_of = ensure_utc(as_of or self.clock.now())
        session = self.calendar.last_completed_session(as_of)
        result, info = self.compute(as_of)
        now = self.clock.now()
        with self.db.session() as s:
            row = s.scalar(
                select(MarketRegimeRecord).where(MarketRegimeRecord.session_date == session)
            )
            if row is None:
                row = MarketRegimeRecord(session_date=session, created_at=now)
                s.add(row)
            row.as_of = as_of
            row.regime = result.regime.value
            row.score = result.score
            row.components = result.components
            row.details = json_safe(result.details)
            row.reasons = list(result.reasons)
            row.policy = info["policy"]
            row.synthetic_data = info["synthetic_data"]
            row.config_sha256 = self.trading.sha256
            AuditRepository(s).record(
                actor,
                "regime.recorded",
                now,
                details={
                    "session": session.isoformat(),
                    "regime": result.regime.value,
                    "score": result.score,
                },
            )
            s.flush()
            return {**regime_dict(row), "missing_symbols": info["missing_symbols"]}

    def latest(self) -> dict[str, Any] | None:
        with self.db.session() as s:
            row = s.scalar(
                select(MarketRegimeRecord).order_by(MarketRegimeRecord.session_date.desc())
            )
            return regime_dict(row) if row is not None else None

    def history(self, start: date | None = None, limit: int = 250) -> list[dict[str, Any]]:
        with self.db.session() as s:
            q = select(MarketRegimeRecord).order_by(MarketRegimeRecord.session_date.desc())
            if start is not None:
                q = q.where(MarketRegimeRecord.session_date >= start)
            return [regime_dict(r) for r in s.scalars(q.limit(limit))]

    def current_action(self, as_of: datetime | None = None) -> dict[str, Any]:
        """The regime and policy the trading loop applies now.

        Disabled regime policy: entries allowed, multiplier 1 (the risk engine's own
        limits still apply). Any error computing the regime: the ``unknown`` policy
        (no new entries), never a permissive default."""
        cfg = self.config.regime
        if not cfg.enabled:
            return {
                "regime": None,
                "allow_new_entries": True,
                "exposure_multiplier": 1.0,
                "exit_positions": False,
                "reasons": ["regime policy disabled"],
            }
        try:
            result, _ = self.compute(as_of)
            regime, reasons = result.regime, list(result.reasons)
            evidence = result.to_dict()
        except Exception as exc:
            log.exception("regime computation failed; applying the unknown-regime policy")
            regime, reasons = Regime.UNKNOWN, [f"regime computation failed: {exc}"]
            evidence = {"details": {}, "components": {}, "score": None}
        action = policy_for(regime, cfg)
        return {
            "regime": regime.value,
            "allow_new_entries": action.allow_new_entries,
            "exposure_multiplier": action.exposure_multiplier,
            "exit_positions": action.exit_positions,
            "reasons": reasons,
            "evidence": evidence,
        }
