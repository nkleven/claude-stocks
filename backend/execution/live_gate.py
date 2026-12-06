"""The live-trading gate, database part.

Live orders need all of:

1. the settings gate (``TRADING_MODE=live``, ``LIVE_TRADING_ENABLED=true``, the
   exact confirmation phrase, ``BROKER=alpaca`` and separate live keys), checked
   when settings load;
2. an administrator's authorization recorded here, for the *exact* trading
   config in force (its SHA-256). Changing the config (a limit, a strategy
   parameter) voids it until an administrator authorizes again;
3. the authorization is granted only when the paper track record meets
   ``paper_trading.min_trading_days`` (sessions with a paper account snapshot
   from the broker taken during that session's regular hours, so reconciling on
   a weekend or overnight adds nothing) and ``paper_trading.min_closed_trades``
   (paper round trips with a known exit price), and while no kill switch or
   halt is active.

An authorization switches nothing on. The system never changes its own mode:
the operator restarts it with the live settings. The track record is reported
as it is; meeting the minimums says nothing about future profitability.
"""

from __future__ import annotations

import math
from datetime import date
from typing import Any

from backend.core.calendar import TradingCalendar, get_calendar
from backend.core.clock import Clock
from backend.core.config import LIVE_TRADING_CONFIRMATION_PHRASE, LoadedTradingConfig, Settings
from backend.core.enums import BrokerName, TradingMode
from backend.core.errors import LiveTradingGateError, LiveTradingNotAuthorizedError
from backend.core.events import EventKind, EventSink, Severity, safe_emit
from backend.core.logging import get_logger
from backend.database.models import AccountSnapshot, LiveAuthorization
from backend.database.repositories.risk import RiskStateRepository
from backend.database.repositories.system import AuditRepository
from backend.database.repositories.trading import (
    LiveAuthorizationRepository,
    TradeRepository,
    broker_snapshots,
)
from backend.database.session import Database
from backend.risk.service import json_safe

log = get_logger(__name__)
MAX_REASON = 500


def _reason(reason: str) -> str:
    text = (reason or "").strip()
    if not text:
        raise ValueError("a reason is required")
    if len(text) > MAX_REASON:
        raise ValueError(f"reason is longer than {MAX_REASON} characters")
    return text


def authorization_dict(row: LiveAuthorization) -> dict[str, Any]:
    return json_safe(
        {
            "id": row.id,
            "config_sha256": row.config_sha256,
            "authorized_by": row.authorized_by,
            "reason": row.reason,
            "track_record": row.track_record,
            "created_at": row.created_at,
            "revoked_at": row.revoked_at,
            "revoked_by": row.revoked_by,
            "revoke_reason": row.revoke_reason,
        }
    )


class LiveGate:
    def __init__(
        self,
        db: Database,
        settings: Settings,
        trading: LoadedTradingConfig,
        clock: Clock,
        calendar: TradingCalendar | None = None,
        events: EventSink | None = None,
    ):
        self.db = db
        self.settings = settings
        self.trading = trading
        self.clock = clock
        self.calendar = calendar or get_calendar()
        self.events = events

    def _trading_days(self, snaps: list[AccountSnapshot]) -> list[date]:
        """Sessions during whose regular hours a broker snapshot was taken."""
        days: set[date] = set()
        for snap in snaps:
            d = snap.session_date
            if d in days or not self.calendar.is_session(d):
                continue
            session = self.calendar.session(d)
            if session.open <= snap.ts <= session.close:
                days.add(d)
        return sorted(days)

    # -- paper track record ---------------------------------------------------------

    def track_record(self) -> dict[str, Any]:
        cfg = self.trading.config.paper_trading
        with self.db.session() as s:
            closed = TradeRepository(s).closed_with_price("paper")
            snaps = broker_snapshots(s, "paper")
            days = self._trading_days(snaps)
            pnl = [t.realized_pnl for t in closed if t.realized_pnl is not None]
            peak, max_dd = -math.inf, 0.0
            for snap in snaps:
                peak = max(peak, snap.equity)
                if peak > 0:
                    max_dd = max(max_dd, (peak - snap.equity) / peak)
            record = {
                "trading_days": len(days),
                "first_day": days[0] if days else None,
                "last_day": days[-1] if days else None,
                "closed_trades": len(closed),
                "winning_trades": sum(1 for x in pnl if x > 0),
                "losing_trades": sum(1 for x in pnl if x < 0),
                "realized_pnl": sum(pnl) if pnl else 0.0,
                "start_equity": snaps[0].equity if snaps else None,
                "latest_equity": snaps[-1].equity if snaps else None,
                "max_drawdown_pct": max_dd if snaps else None,
                "required": {
                    "min_trading_days": cfg.min_trading_days,
                    "min_closed_trades": cfg.min_closed_trades,
                },
            }
        record["meets_minimums"] = (
            record["trading_days"] >= cfg.min_trading_days
            and record["closed_trades"] >= cfg.min_closed_trades
        )
        record["note"] = (
            "Paper results on simulated fills; they do not predict live results and meeting "
            "the minimums is not evidence of profitability."
        )
        return json_safe(record)

    # -- status ---------------------------------------------------------------------

    def settings_gate(self) -> dict[str, Any]:
        s = self.settings
        confirmation = (
            s.live_trading_confirmation.get_secret_value() if s.live_trading_confirmation else None
        )
        return {
            "trading_mode": s.trading_mode.value,
            "live_trading_enabled": s.live_trading_enabled,
            "confirmation_phrase_set": confirmation == LIVE_TRADING_CONFIRMATION_PHRASE,
            "broker": s.broker.value,
            "live_keys_configured": s.broker_credentials(live=True) is not None,
        }

    def _active(self, s: Any) -> LiveAuthorization | None:
        for row in LiveAuthorizationRepository(s).active():
            if row.config_sha256 == self.trading.sha256:
                return row
        return None

    def status(self) -> dict[str, Any]:
        gate = self.settings_gate()
        with self.db.session() as s:
            active = self._active(s)
            current = authorization_dict(active) if active else None
            others = [
                authorization_dict(r)
                for r in LiveAuthorizationRepository(s).active()
                if r.config_sha256 != self.trading.sha256
            ]
        problems = self._problems(gate, current is not None)
        return json_safe(
            {
                "settings_gate": gate,
                "authorization": current,
                "void_authorizations": others,
                "config_sha256": self.trading.sha256,
                "track_record": self.track_record(),
                "live_orders_allowed": not problems,
                "blocking": problems,
            }
        )

    def _problems(self, gate: dict[str, Any], authorized: bool) -> list[str]:
        problems = []
        if gate["trading_mode"] != TradingMode.LIVE.value:
            problems.append("TRADING_MODE is not live")
        if not gate["live_trading_enabled"]:
            problems.append("LIVE_TRADING_ENABLED is not true")
        if not gate["confirmation_phrase_set"]:
            problems.append("LIVE_TRADING_CONFIRMATION is not the exact phrase")
        if gate["broker"] != BrokerName.ALPACA.value:
            problems.append("BROKER is not alpaca")
        if not gate["live_keys_configured"]:
            problems.append("live API keys are not configured")
        if not authorized:
            problems.append(
                "no administrator authorization for the trading config in force "
                f"(sha256 {self.trading.sha256[:12]})"
            )
        return problems

    def require(self) -> None:
        """Raise unless live orders are allowed right now."""
        with self.db.session() as s:
            authorized = self._active(s) is not None
        problems = self._problems(self.settings_gate(), authorized)
        if problems:
            raise LiveTradingNotAuthorizedError("live orders refused: " + "; ".join(problems))

    # -- changes (administrators only; the API and CLI enforce the role) --------------

    def authorize(self, actor: str, reason: str) -> dict[str, Any]:
        text = _reason(reason)
        record = self.track_record()
        if not record["meets_minimums"]:
            req = record["required"]
            raise LiveTradingGateError(
                "the paper track record does not meet the minimums: "
                f"{record['trading_days']} of {req['min_trading_days']} trading days, "
                f"{record['closed_trades']} of {req['min_closed_trades']} closed trades"
            )
        now = self.clock.now()
        with self.db.session() as s:
            state = RiskStateRepository(s).get()
            if state is not None and (state.kill_switch or state.halted):
                raise LiveTradingGateError(
                    "cannot authorize live trading while the kill switch or a halt is active"
                )
            if self._active(s) is not None:
                raise LiveTradingGateError(
                    "live trading is already authorized for this trading config"
                )
            row = LiveAuthorizationRepository(s).add(
                config_sha256=self.trading.sha256,
                authorized_by=actor,
                reason=text,
                track_record=record,
                created_at=now,
            )
            AuditRepository(s).record(
                actor,
                "live.authorized",
                now,
                "live_authorization",
                row.id,
                {"reason": text, "config_sha256": self.trading.sha256, "track_record": record},
            )
            out = authorization_dict(row)
        log.warning(
            "live trading authorized (takes effect only when started in live mode)",
            extra={"actor": actor, "config_sha256": self.trading.sha256},
        )
        safe_emit(
            self.events,
            EventKind.LIVE_GATE,
            "Live trading authorized",
            f"{actor} authorized live trading for trading config "
            f"{self.trading.sha256[:12]}.\nReason: {text}\n\nIt takes effect only when the "
            "system is started with the live settings. Live orders use real money.",
            details={"authorization_id": out["id"], "config_sha256": self.trading.sha256},
        )
        return out

    def revoke(self, actor: str, reason: str) -> dict[str, Any]:
        """Revoke every active authorization (whatever config it was for)."""
        text = _reason(reason)
        now = self.clock.now()
        with self.db.session() as s:
            rows = LiveAuthorizationRepository(s).active()
            if not rows:
                raise LiveTradingGateError("no active live-trading authorization to revoke")
            for row in rows:
                row.revoked_at = now
                row.revoked_by = actor
                row.revoke_reason = text
                AuditRepository(s).record(
                    actor,
                    "live.revoked",
                    now,
                    "live_authorization",
                    row.id,
                    {"reason": text},
                )
            out = [authorization_dict(r) for r in rows]
        log.warning("live trading authorization revoked", extra={"actor": actor})
        safe_emit(
            self.events,
            EventKind.LIVE_GATE,
            "Live trading authorization revoked",
            f"{actor} revoked {len(out)} live-trading authorization(s).\nReason: {text}",
            severity=Severity.WARNING,
            details={"revoked": [r["id"] for r in out]},
        )
        return {"revoked": out}
