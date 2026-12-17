"""Once per session: ask Claude for the next session's decisions and store them.

``ClaudeTraderService.run`` is called by the worker's market-analysis job after
the scanner. It never raises: every outcome is a stored ``claude_trader_calls``
row and a returned summary. Any problem (live mode, no key, call limit, monthly
budget, an API error, a refusal, truncated or malformed output) means no new
decisions, so the next session is HOLD for this strategy, and the worker carries
on. The same object is the strategy's read-only decision source
(``plan_for``) and feeds the API panel (``summary``).
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, date, datetime
from typing import Any

from pydantic import SecretStr
from sqlalchemy import func, select

from backend.core.calendar import TradingCalendar
from backend.core.clock import Clock
from backend.core.config import LoadedTradingConfig
from backend.core.events import EventKind, EventSink, safe_emit
from backend.core.logging import get_logger, redact
from backend.database.models import ClaudeTraderCall, Trade
from backend.database.repositories.system import AuditRepository
from backend.database.session import Database
from backend.llm.client import ClaudeClient, LLMResult
from backend.llm.prompt import DECISION_SCHEMA, PROMPT_VERSION, prompt_sha256, system_prompt
from backend.strategies.claude_trader.context import ContextBuilder
from backend.strategies.claude_trader.strategy import NAME, ClaudeTraderParams, StoredPlan
from backend.strategies.claude_trader.validation import validate_decisions

log = get_logger(__name__)

NO_KEY = "Claude API key not configured"
RISK_LIMIT_FIELDS = (
    "max_risk_per_trade_pct",
    "max_position_pct",
    "max_gross_exposure_pct",
    "max_portfolio_risk_pct",
    "max_sector_exposure_pct",
    "max_open_positions",
    "max_daily_loss_pct",
    "require_stop_loss",
    "allow_short",
)

ClientFactory = Callable[[str, ClaudeTraderParams], ClaudeClient]


def _default_client(api_key: str, params: ClaudeTraderParams) -> ClaudeClient:
    return ClaudeClient(api_key, model=params.model, effort=params.effort)


class ClaudeTraderService:
    def __init__(
        self,
        db: Database,
        trading: LoadedTradingConfig,
        clock: Clock,
        calendar: TradingCalendar,
        *,
        mode: str,
        api_key: SecretStr | str | None,
        events: EventSink | None = None,
        client_factory: ClientFactory | None = None,
    ):
        self.db = db
        self.trading = trading
        self.clock = clock
        self.calendar = calendar
        self._mode = mode
        raw = api_key.get_secret_value() if isinstance(api_key, SecretStr) else api_key
        self._api_key = (raw or "").strip() or None
        self.events = events
        self.client_factory = client_factory or _default_client

    # -- configuration -------------------------------------------------------------------

    @property
    def mode(self) -> str:
        return self._mode

    @property
    def enabled(self) -> bool:
        entry = self.trading.config.strategies.get(NAME)
        return bool(entry and entry.enabled)

    @property
    def params(self) -> ClaudeTraderParams:
        entry = self.trading.config.strategies.get(NAME)
        return ClaudeTraderParams.model_validate(dict(entry.params) if entry else {})

    @property
    def key_configured(self) -> bool:
        return self._api_key is not None

    def system_prompt(self) -> str:
        risk = self.trading.config.risk
        p = self.params
        return system_prompt(
            {name: getattr(risk, name) for name in RISK_LIMIT_FIELDS},
            {
                "max_new_entries_per_day": p.max_new_entries_per_day,
                "stop_distance_atr": [0.5, 4.0],
                "max_extension_atr_above_sma20": 2.0,
            },
        )

    # -- the daily decision ----------------------------------------------------------------

    def run(self, *, as_of: datetime, actor: str = "worker") -> dict[str, Any]:
        """Decide for the session after ``as_of``'s session. Never raises."""
        try:
            return self._run(as_of, actor)
        except Exception as exc:
            log.exception("claude_trader run failed")
            error = redact(f"{type(exc).__name__}: {exc}")[:500]
            safe_emit(
                self.events,
                EventKind.JOB_FAILURE,
                "Claude trader step failed",
                f"The claude_trader decision step failed; the next session is HOLD for it. {error}",
                dedup_key=f"claude-trader-failed:{as_of.date().isoformat()}",
            )
            return {"status": "error", "error": error}

    def _run(self, as_of: datetime, actor: str) -> dict[str, Any]:
        if not self.enabled:
            return {"status": "disabled"}
        p = self.params
        # Data from the last completed session; decisions for the session after it.
        session = self.calendar.last_completed_session(as_of)
        for_session = self.calendar.next_session(session)
        base = {"as_of": as_of, "session_date": session, "for_session": for_session, "actor": actor}
        if self.mode != "paper":
            safe_emit(
                self.events,
                EventKind.AUTOPILOT,
                "Claude trader refused: not paper mode",
                "claude_trader is enabled but the trading mode is not paper. It made no API "
                "call and every symbol is HOLD. It only ever runs on paper.",
                dedup_key=f"claude-trader-live:{for_session.isoformat()}",
            )
            return self._store(
                status="refused_live", reason="paper only: trading mode is not paper", **base
            )
        with self.db.session() as s:
            done = s.scalar(
                select(ClaudeTraderCall.id).where(
                    ClaudeTraderCall.mode == self.mode,
                    ClaudeTraderCall.for_session == for_session,
                    ClaudeTraderCall.status == "ok",
                )
            )
        if done is not None:
            return {
                "status": "already_decided",
                "call_id": done,
                "for_session": for_session.isoformat(),
            }
        if self._api_key is None:
            return self._store(status="no_api_key", reason=NO_KEY, **base)
        today = self.calendar.local_date(self.clock.now())
        if self._calls_on(today) >= p.max_calls_per_day:
            return self._store(
                status="call_limit",
                reason=f"max_calls_per_day ({p.max_calls_per_day}) reached",
                **base,
            )
        spent = self.month_to_date_cost()
        if spent >= p.monthly_budget_usd:
            safe_emit(
                self.events,
                EventKind.AUTOPILOT,
                "Claude trader monthly budget reached",
                f"Estimated Claude API spend this month is ${spent:.2f}, at or above the "
                f"${p.monthly_budget_usd:.2f} budget. No more calls until next month; "
                "claude_trader is HOLD until then.",
                dedup_key=f"claude-trader-budget:{today.strftime('%Y-%m')}",
            )
            return self._store(
                status="budget_exhausted",
                reason=f"monthly budget ${p.monthly_budget_usd:.2f} reached (spent ${spent:.2f})",
                **base,
            )
        system = self.system_prompt()
        with self.db.session() as s:
            built = ContextBuilder(
                s, self.trading.config, self.calendar, mode=self.mode, strategy_name=NAME
            ).build(as_of, p.max_candidates)
        if not built.symbols:
            return self._store(
                status="no_candidates",
                reason="no scanner candidates or open positions at this decision time",
                system=system,
                context=built.payload,
                **base,
            )
        user = (
            "Point-in-time snapshot (JSON). Return one decision per symbol in `candidates`.\n\n"
            + json.dumps(built.payload, sort_keys=True, separators=(",", ":"), default=str)
        )
        client = self.client_factory(self._api_key, p)
        result = client.structured(system=system, user=user, schema=DECISION_SCHEMA)
        common = {
            "system": system,
            "context": built.payload,
            "prompt_hash": prompt_sha256(system, user),
            "result": result,
            **base,
        }
        if not result.ok:
            reasons = {
                "refusal": "Claude declined the request (refusal); session is HOLD",
                "max_tokens": "the response was cut off at max_tokens; session is HOLD",
                "malformed": "the response was not valid JSON for the schema; session is HOLD",
                "timeout": "the Claude API timed out; session is HOLD",
                "api_error": "the Claude API returned an error; session is HOLD",
            }
            reason = f"{reasons.get(result.status, result.status)} ({result.error or ''})"
            safe_emit(
                self.events,
                EventKind.PROVIDER_FAILURE,
                f"Claude trader: no decisions ({result.status})",
                f"{reason}. The worker carried on; claude_trader is HOLD for "
                f"{for_session.isoformat()}.",
                dedup_key=f"claude-trader-call:{for_session.isoformat()}",
            )
            return self._store(status=result.status, reason=reason[:1000], **common)
        assert result.data is not None
        checked = validate_decisions(
            result.data.get("decisions"),
            built.facts,
            max_new_entries=p.max_new_entries_per_day,
            strategy_name=NAME,
        )
        for d in checked.dropped:
            log.info(
                "claude_trader decision dropped", extra={"symbol": d["symbol"], "why": d["why"]}
            )
        return self._store(
            status="ok",
            reason=str(result.data.get("market_view") or "")[:1000] or None,
            decisions=checked.accepted,
            dropped=checked.dropped,
            **common,
        )

    def _store(
        self,
        *,
        status: str,
        reason: str | None,
        as_of: datetime,
        session_date: date,
        for_session: date,
        actor: str,
        system: str | None = None,
        context: dict[str, Any] | None = None,
        prompt_hash: str | None = None,
        result: LLMResult | None = None,
        decisions: list[dict[str, Any]] | None = None,
        dropped: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        p = self.params
        now = self.clock.now()
        usage = result.usage if result is not None else None
        with self.db.session() as s:
            row = ClaudeTraderCall(
                created_at=now,
                as_of=as_of,
                session_date=session_date,
                for_session=for_session,
                mode=self.mode,
                status=status,
                reason=reason,
                api_called=result is not None,
                model_requested=p.model,
                model_used=result.model if result is not None else None,
                effort=p.effort,
                prompt_version=PROMPT_VERSION,
                prompt_sha256=prompt_hash,
                system_prompt=system,
                context=context,
                raw_response=result.raw_text if result is not None else None,
                parsed=result.data if result is not None else None,
                decisions=decisions or [],
                dropped=dropped or [],
                stop_reason=result.stop_reason if result is not None else None,
                request_id=result.request_id if result is not None else None,
                input_tokens=usage.input_tokens if usage else 0,
                output_tokens=usage.output_tokens if usage else 0,
                cache_read_tokens=usage.cache_read_input_tokens if usage else 0,
                cache_creation_tokens=usage.cache_creation_input_tokens if usage else 0,
                cost_usd=result.cost_usd if result is not None else 0.0,
                duration_ms=result.duration_ms if result is not None else 0,
                config_sha256=self.trading.sha256,
                actor=actor,
            )
            s.add(row)
            s.flush()
            call_id = row.id
            summary = {
                "status": status,
                "call_id": call_id,
                "for_session": for_session.isoformat(),
                "reason": reason,
                "api_called": result is not None,
                "decisions": len(decisions or []),
                "actionable": sum(1 for d in decisions or [] if d["action"] != "HOLD"),
                "dropped": len(dropped or []),
                "cost_usd": row.cost_usd,
                "model_used": row.model_used,
            }
            AuditRepository(s).record(
                actor,
                "claude_trader.decision",
                now,
                entity_type="claude_trader_call",
                entity_id=call_id,
                details={k: v for k, v in summary.items() if k != "reason"},
            )
        log.info(
            "claude_trader decision step", extra={k: v for k, v in summary.items() if k != "reason"}
        )
        return summary

    # -- read side ------------------------------------------------------------------------

    def plan_for(self, session: date) -> StoredPlan | None:
        """The latest successful decisions for ``session`` (the strategy's input)."""
        with self.db.session() as s:
            row = s.scalar(
                select(ClaudeTraderCall)
                .where(
                    ClaudeTraderCall.mode == self.mode,
                    ClaudeTraderCall.for_session == session,
                    ClaudeTraderCall.status == "ok",
                    ClaudeTraderCall.created_at <= self.clock.now(),
                )
                .order_by(ClaudeTraderCall.id.desc())
                .limit(1)
            )
            if row is None:
                return None
            return StoredPlan(
                call_id=row.id,
                for_session=row.for_session,
                decisions={d["symbol"]: d for d in row.decisions or [] if "symbol" in d},
            )

    def _month_start(self) -> datetime:
        today = self.calendar.local_date(self.clock.now())
        return datetime(today.year, today.month, 1, tzinfo=UTC)

    def month_to_date_cost(self) -> float:
        with self.db.session() as s:
            value = s.scalar(
                select(func.coalesce(func.sum(ClaudeTraderCall.cost_usd), 0.0)).where(
                    ClaudeTraderCall.created_at >= self._month_start()
                )
            )
        return float(value or 0.0)

    def _calls_on(self, day: date) -> int:
        start = datetime(day.year, day.month, day.day, tzinfo=UTC)
        with self.db.session() as s:
            rows = s.scalars(
                select(ClaudeTraderCall.created_at).where(
                    ClaudeTraderCall.api_called.is_(True),
                    ClaudeTraderCall.created_at >= start,
                )
            )
            return sum(1 for ts in rows if self.calendar.local_date(ts) == day)

    def summary(self, limit: int = 10) -> dict[str, Any]:
        """For the AI analysis panel: latest decisions, month-to-date cost, results."""
        p = self.params
        with self.db.session() as s:
            calls = list(
                s.scalars(
                    select(ClaudeTraderCall)
                    .where(ClaudeTraderCall.mode == self.mode)
                    .order_by(ClaudeTraderCall.id.desc())
                    .limit(limit)
                )
            )
            latest = next((c for c in calls if c.status == "ok"), None)
            trades = list(
                s.scalars(select(Trade).where(Trade.mode == self.mode, Trade.strategy == NAME))
            )
        closed = [t for t in trades if t.status == "closed" and t.realized_pnl is not None]
        wins = [t for t in closed if t.realized_pnl > 0]
        losses = [t for t in closed if t.realized_pnl < 0]
        spent = self.month_to_date_cost()
        return {
            "enabled": self.enabled,
            "mode": self.mode,
            "paper_only": True,
            "key_configured": self.key_configured,
            "model": p.model,
            "effort": p.effort,
            "limits": p.model_dump(
                include={"max_candidates", "max_new_entries_per_day", "max_calls_per_day"}
            ),
            "cost": {
                "month_to_date_usd": round(spent, 4),
                "monthly_budget_usd": p.monthly_budget_usd,
                "remaining_usd": round(max(0.0, p.monthly_budget_usd - spent), 4),
                "budget_exhausted": spent >= p.monthly_budget_usd,
                "estimate_note": "Estimated from token usage at list prices; not an invoice.",
            },
            "latest": _call_doc(latest, full=True) if latest is not None else None,
            "recent_calls": [_call_doc(c) for c in calls],
            "results": {
                "trades": len(trades),
                "open": sum(1 for t in trades if t.status == "open"),
                "closed": len(closed),
                "wins": len(wins),
                "losses": len(losses),
                "win_rate": round(len(wins) / len(closed), 4) if closed else None,
                "realized_pnl": round(sum(t.realized_pnl for t in closed), 2),
            },
            "disclaimer": (
                "Paper only. Claude's confidence is uncalibrated. No promise of profit: the "
                "risk engine sizes and approves every order and can reject any proposal."
            ),
        }

    def call(self, call_id: int) -> dict[str, Any] | None:
        with self.db.session() as s:
            row = s.get(ClaudeTraderCall, call_id)
            return _call_doc(row, full=True) if row is not None else None


def _call_doc(row: ClaudeTraderCall, *, full: bool = False) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "id": row.id,
        "created_at": row.created_at.isoformat(),
        "for_session": row.for_session.isoformat(),
        "status": row.status,
        "reason": row.reason,
        "api_called": row.api_called,
        "model_used": row.model_used,
        "cost_usd": row.cost_usd,
        "tokens": {
            "input": row.input_tokens,
            "output": row.output_tokens,
            "cache_read": row.cache_read_tokens,
            "cache_creation": row.cache_creation_tokens,
        },
        "actionable": sum(1 for d in row.decisions or [] if d.get("action") != "HOLD"),
        "dropped": len(row.dropped or []),
    }
    if full:
        doc["decisions"] = row.decisions or []
        doc["dropped_decisions"] = row.dropped or []
    return doc
