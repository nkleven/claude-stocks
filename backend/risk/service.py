"""Risk controls: the kill switch, automatic halts, account snapshots and dry-run
evaluations, all persisted and audited.

Decisions are made only by the pure ``RiskEngine``. This module gathers the
engine's inputs (the stored controls, stored bars) and records what it decided.
It never changes a limit: limits come from an immutable, validated config.
Paper service bundles reload tighten-only operator settings between operations.

* **Kill switch.** Blocks every order, exits included, until an administrator
  turns it off. Any trader may turn it on; turning it off needs an admin and a
  reason. Both are audited.
* **Halt.** Set automatically when an account snapshot reaches the daily-loss or
  drawdown limit. Blocks new positions (exits stay allowed) until an
  administrator resets it with a reason. A reset re-bases the daily-loss
  reference for the current session and the drawdown peak to the latest equity,
  so the loss already taken does not halt trading again at once; the limits
  themselves do not change. Paper-only daily-loss recovery may clear a prior
  session's halt after clean reconciliation; it never resets drawdown or the
  kill switch. A separately confirmed administrator paper-run reset may rebase
  flat-account references and starts a new evidence namespace.
* **Account snapshots.** Equity readings (Phase 6: from the broker after each
  reconciliation). Each one is checked against both loss limits.
* **Dry runs.** A person describes a portfolio and an order; the engine
  evaluates it against stored prices and the live controls, and the decision is
  stored with every check. No order is created, and a dry run never trips or
  clears a halt.
"""

from __future__ import annotations

import math
import re
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta
from enum import Enum
from typing import Any

import numpy as np
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.core.calendar import NY, TradingCalendar
from backend.core.clock import Clock, ensure_utc
from backend.core.config import LoadedTradingConfig, normalize_symbol
from backend.core.enums import OrderIntent, OrderSide, Timeframe
from backend.core.errors import DuplicateOrderError, RiskControlStateError
from backend.core.events import EventKind, EventSink, Severity, safe_emit
from backend.core.logging import get_logger
from backend.data.quality import bar_series_freshness
from backend.database.models import (
    AccountSnapshot,
    Order,
    PaperRun,
    PlatformSecret,
    Reconciliation,
    RiskDecisionRecord,
    RiskState,
    Trade,
)
from backend.database.repositories.market import BarRepository, InstrumentRepository
from backend.database.repositories.paper_runs import active_run_id
from backend.database.repositories.risk import (
    AccountSnapshotRepository,
    RiskDecisionRepository,
    RiskStateRepository,
)
from backend.database.repositories.system import AuditRepository
from backend.database.session import Database
from backend.risk.approval import ApprovedOrder, approve
from backend.risk.engine import RiskEngine
from backend.risk.models import (
    ControlState,
    HaltReason,
    Holding,
    MarketState,
    OrderProposal,
    PendingOrder,
    PortfolioState,
    PriceSnapshot,
    RiskDecision,
    SymbolMarket,
)

log = get_logger(__name__)

MAX_REASON = 500
MAX_KEY = 128
MAX_SYMBOLS = 200


# -- inputs ------------------------------------------------------------------------------


@dataclass(frozen=True)
class HoldingInput:
    symbol: str
    qty: int  # signed: negative for a short
    avg_price: float
    market_price: float | None = None  # default: the latest stored close


@dataclass(frozen=True)
class PendingInput:
    symbol: str
    side: OrderSide
    intent: OrderIntent
    qty: int
    price: float
    idempotency_key: str


@dataclass(frozen=True)
class PortfolioInput:
    """A portfolio described by the person running a dry run."""

    equity: float
    cash: float
    buying_power: float | None = None  # default: cash
    start_of_day_equity: float | None = None  # default: equity (no loss today)
    peak_equity: float | None = None  # default: the larger of equity and start of day
    holdings: Sequence[HoldingInput] = ()
    pending: Sequence[PendingInput] = ()
    orders_today: int = 0
    used_keys: Sequence[str] = ()


@dataclass(frozen=True)
class ProposalInput:
    symbol: str
    side: OrderSide
    intent: OrderIntent
    stop: float | None = None
    target: float | None = None
    requested_qty: int | None = None
    reference_price: float | None = None  # default: the latest stored close
    strategy: str | None = None
    idempotency_key: str | None = None  # default: a new unique key


@dataclass(frozen=True)
class SnapshotResult:
    snapshot_id: int
    session_date: date
    equity: float
    daily_reference_equity: float | None
    peak_equity: float | None
    daily_loss_pct: float | None
    drawdown_pct: float | None
    halt_triggered: HaltReason | None
    halted: bool
    halt_reason: str | None
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class FlatPaperConnection:
    broker: str
    run_id: int
    credential_version: int
    account_fingerprint: str
    equity: float
    cash: float
    buying_power: float
    verified_at: datetime
    positions: int
    open_orders: int
    gross_exposure: float


# -- helpers -----------------------------------------------------------------------------


def json_safe(value: Any) -> Any:
    """Plain JSON: no NaN/inf (PostgreSQL JSONB rejects them), numpy, enums or datetimes."""
    if isinstance(value, Mapping):
        return {str(k): json_safe(v) for k, v in value.items()}
    if isinstance(value, list | tuple | set | frozenset):
        return [json_safe(v) for v in value]
    if isinstance(value, np.ndarray):
        return [json_safe(v) for v in value.tolist()]
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, datetime | date):
        return value.isoformat()
    if isinstance(value, np.generic):
        value = value.item()
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def _reason(reason: str) -> str:
    text = (reason or "").strip()
    if not text:
        raise ValueError("a reason is required")
    if len(text) > MAX_REASON:
        raise ValueError(f"reason is longer than {MAX_REASON} characters")
    return text


def _loss(reference: float | None, equity: float) -> float | None:
    if reference is None or not math.isfinite(reference) or reference <= 0:
        return None
    return max(0.0, (reference - equity) / reference)


class RiskService:
    def __init__(
        self,
        db: Database,
        trading: LoadedTradingConfig,
        clock: Clock,
        calendar: TradingCalendar,
        account_mode: str = "paper",
        events: EventSink | None = None,
    ):
        if account_mode not in ("paper", "live"):
            raise ValueError("account_mode must be 'paper' or 'live'")
        self.db = db
        self.trading = trading
        self.config = trading.config
        self.clock = clock
        self.calendar = calendar
        self.account_mode = account_mode
        self.events = events
        self.engine = RiskEngine(self.config.risk, trading.sha256)

    # -- reading ---------------------------------------------------------------------

    def controls(self) -> ControlState:
        with self.db.session() as s:
            row = RiskStateRepository(s).get()
            return self._controls(row)

    @staticmethod
    def _controls(row: RiskState | None) -> ControlState:
        if row is None:
            return ControlState()
        return ControlState(
            kill_switch=row.kill_switch,
            kill_switch_reason=row.kill_switch_reason,
            halted=row.halted,
            halt_reason=row.halt_reason,
        )

    def status(self) -> dict[str, Any]:
        """The controls, the limits in force and where the account stands against them."""
        with self.db.session() as s:
            row = RiskStateRepository(s).get()
            latest = AccountSnapshotRepository(s).latest(self.account_mode)
            state = self._state_dict(row)
            account = None
            if latest is not None:
                account = {
                    "ts": latest.ts.isoformat(),
                    "session_date": latest.session_date.isoformat(),
                    "source": latest.source,
                    "equity": latest.equity,
                    "cash": latest.cash,
                    "buying_power": latest.buying_power,
                    "gross_exposure": latest.gross_exposure,
                    "positions": latest.positions,
                    "daily_reference_equity": latest.daily_reference_equity,
                    "peak_equity": latest.peak_equity,
                    "daily_loss_pct": _loss(latest.daily_reference_equity, latest.equity),
                    "drawdown_pct": _loss(latest.peak_equity, latest.equity),
                }
        risk = self.config.risk
        return json_safe(
            {
                **state,
                "trading_allowed": not state["kill_switch"] and not state["halted"],
                "exits_allowed": not state["kill_switch"],
                "account_mode": self.account_mode,
                "account": account,
                "limits": risk.model_dump(),
                "config_sha256": self.trading.sha256,
            }
        )

    @staticmethod
    def _state_dict(row: RiskState | None) -> dict[str, Any]:
        if row is None:
            return {
                "kill_switch": False,
                "kill_switch_reason": None,
                "kill_switch_by": None,
                "kill_switch_at": None,
                "halted": False,
                "halt_reason": None,
                "halted_at": None,
                "halt_details": {},
                "peak_equity": None,
                "daily_reference_session": None,
                "daily_reference_equity": None,
                "last_reset_at": None,
                "last_reset_by": None,
                "last_reset_reason": None,
            }
        return {
            "kill_switch": row.kill_switch,
            "kill_switch_reason": row.kill_switch_reason,
            "kill_switch_by": row.kill_switch_by,
            "kill_switch_at": row.kill_switch_at,
            "halted": row.halted,
            "halt_reason": row.halt_reason,
            "halted_at": row.halted_at,
            "halt_details": row.halt_details or {},
            "peak_equity": row.peak_equity,
            "daily_reference_session": row.daily_reference_session,
            "daily_reference_equity": row.daily_reference_equity,
            "last_reset_at": row.last_reset_at,
            "last_reset_by": row.last_reset_by,
            "last_reset_reason": row.last_reset_reason,
        }

    # -- kill switch -----------------------------------------------------------------

    def activate_kill_switch(self, actor: str, reason: str) -> dict[str, Any]:
        """Block every order now. Any trader may do this; it is never refused."""
        text = _reason(reason)
        now = self.clock.now()
        with self.db.session() as s:
            row = RiskStateRepository(s).lock(now)
            if row.kill_switch:
                changed = False
            else:
                row.kill_switch = True
                row.kill_switch_reason = text
                row.kill_switch_by = actor
                row.kill_switch_at = now
                row.updated_at = now
                changed = True
                AuditRepository(s).record(
                    actor,
                    "risk.kill_switch_activated",
                    now,
                    "risk_state",
                    row.id,
                    {"reason": text},
                )
        if changed:
            log.warning("kill switch activated", extra={"actor": actor, "reason": text})
            safe_emit(
                self.events,
                EventKind.EMERGENCY_SHUTDOWN,
                "Kill switch activated: all orders blocked",
                f"{actor} activated the kill switch at {now.isoformat()}.\nReason: {text}\n\n"
                "No order (entries or exits) passes the risk engine until an administrator "
                "turns it off. Broker-side stop-loss orders already placed stay active.",
                details={"actor": actor, "reason": text},
            )
        return {**self.status(), "changed": changed}

    def deactivate_kill_switch(self, actor: str, reason: str) -> dict[str, Any]:
        """Admin only (enforced by the API and the CLI's confirmation)."""
        text = _reason(reason)
        now = self.clock.now()
        with self.db.session() as s:
            row = RiskStateRepository(s).lock(now)
            if not row.kill_switch:
                raise RiskControlStateError("the kill switch is not active")
            previous = {
                "reason": row.kill_switch_reason,
                "by": row.kill_switch_by,
                "at": row.kill_switch_at.isoformat() if row.kill_switch_at else None,
            }
            row.kill_switch = False
            row.kill_switch_reason = None
            row.kill_switch_by = None
            row.kill_switch_at = None
            row.updated_at = now
            AuditRepository(s).record(
                actor,
                "risk.kill_switch_deactivated",
                now,
                "risk_state",
                row.id,
                {"reason": text, "previous": previous},
            )
        log.warning("kill switch deactivated", extra={"actor": actor, "reason": text})
        safe_emit(
            self.events,
            EventKind.EMERGENCY_SHUTDOWN,
            "Kill switch turned off: trading allowed again",
            f"{actor} turned the kill switch off.\nReason: {text}",
            severity=Severity.WARNING,
            details={"actor": actor, "reason": text},
        )
        return {**self.status(), "changed": True}

    # -- halts -----------------------------------------------------------------------

    def start_paper_connection(
        self,
        session: Session,
        evidence: FlatPaperConnection,
        *,
        actor: str,
        reason: str,
    ) -> int:
        """A human-authorized new run, using an actually verified empty paper account."""
        now, verified_at = self.clock.now(), ensure_utc(evidence.verified_at)
        if self.account_mode != "paper" or actor == "system" or not actor.strip():
            raise RiskControlStateError("A human administrator must connect a paper-only account.")
        text = _reason(reason)
        run = session.get(PaperRun, evidence.run_id)
        version = session.scalar(
            select(PlatformSecret.version).where(PlatformSecret.name == "paper-broker")
        )
        if (
            evidence.broker not in ("alpaca", "simulated")
            or evidence.credential_version < 1
            or version != evidence.credential_version
            or re.fullmatch(r"[a-f0-9]{64}", evidence.account_fingerprint) is None
            or run is None
            or run.broker != evidence.broker
            or run.account_fingerprint != evidence.account_fingerprint
            or run.is_legacy
            or run.actor != actor
            or not now - timedelta(minutes=5) <= run.started_at <= now
            or active_run_id(session, "paper", evidence.broker) != evidence.run_id
            or not now - timedelta(minutes=5) <= verified_at <= now
            or not all(
                math.isfinite(value)
                for value in (
                    evidence.equity,
                    evidence.cash,
                    evidence.buying_power,
                    evidence.gross_exposure,
                )
            )
            or evidence.equity <= 0
            or evidence.buying_power < 0
            or evidence.positions != 0
            or evidence.open_orders != 0
            or not 0 <= evidence.gross_exposure <= 0.01
            or session.scalar(select(Order.id).where(Order.paper_run_id == run.id).limit(1))
            is not None
            or session.scalar(select(Trade.id).where(Trade.paper_run_id == run.id).limit(1))
            is not None
            or session.scalar(
                select(AccountSnapshot.id)
                .where(
                    AccountSnapshot.paper_run_id == run.id,
                )
                .limit(1)
            )
            is not None
            or session.scalar(
                select(Reconciliation.id)
                .where(
                    Reconciliation.paper_run_id == run.id,
                )
                .limit(1)
            )
            is not None
        ):
            raise RiskControlStateError(
                "Fresh, account-bound paper connection evidence is required."
            )
        if RiskStateRepository(session).lock(now).kill_switch:
            raise RiskControlStateError("Connecting a paper account cannot bypass the kill switch.")
        snapshot = AccountSnapshotRepository(session).add(
            ts=verified_at,
            session_date=self.session_of(verified_at),
            mode="paper",
            paper_run_id=run.id,
            source=f"broker:{evidence.broker}",
            equity=evidence.equity,
            cash=evidence.cash,
            buying_power=evidence.buying_power,
            gross_exposure=evidence.gross_exposure,
            positions=evidence.positions,
            daily_reference_equity=evidence.equity,
            peak_equity=evidence.equity,
            halt_triggered=None,
            recorded_by=actor,
            recorded_at=now,
        )
        rec = Reconciliation(
            mode="paper",
            broker=evidence.broker,
            paper_run_id=run.id,
            status="ok",
            account={
                "equity": evidence.equity,
                "cash": evidence.cash,
                "buying_power": evidence.buying_power,
                "account_fingerprint": evidence.account_fingerprint,
                "credential_version": evidence.credential_version,
                "verification": "read-only flat-account setup",
            },
            positions=[],
            orders_checked=0,
            orders_updated=0,
            discrepancies=[],
            snapshot_id=snapshot.id,
            triggered_by=actor,
            started_at=verified_at,
            finished_at=now,
        )
        session.add(rec)
        session.flush()
        self.reset_paper_run(
            session,
            broker=evidence.broker,
            snapshot_id=snapshot.id,
            actor=actor,
            reason=text,
        )
        AuditRepository(session).record(
            actor,
            "risk.paper_connection_verified",
            now,
            "paper_run",
            run.id,
            {
                "reason": text,
                "account_fingerprint": evidence.account_fingerprint,
                "credential_version": evidence.credential_version,
                "reconciliation_id": rec.id,
                "snapshot_id": snapshot.id,
                "reference_equity": evidence.equity,
            },
        )
        return rec.id

    def reset_paper_run(
        self,
        session: Session,
        *,
        broker: str,
        snapshot_id: int,
        actor: str,
        reason: str,
    ) -> None:
        """Explicit human admin reset, atomically with the paper-run rollover."""
        if self.account_mode != "paper" or actor == "system":
            raise RiskControlStateError("A human administrator must authorize a paper-only reset.")
        text, now = _reason(reason), self.clock.now()
        row = RiskStateRepository(session).lock(now)
        if row.kill_switch:
            raise RiskControlStateError(
                "The paper reset cannot turn off or bypass the kill switch."
            )
        snapshot = session.get(AccountSnapshot, snapshot_id)
        rec = session.scalar(
            select(Reconciliation)
            .where(
                Reconciliation.mode == "paper",
                Reconciliation.broker == broker,
            )
            .order_by(Reconciliation.id.desc())
            .limit(1)
        )
        if (
            snapshot is None
            or rec is None
            or rec.snapshot_id != snapshot_id
            or rec.status != "ok"
            or rec.positions
            or snapshot.positions
            or snapshot.mode != "paper"
            or snapshot.source != f"broker:{broker}"
            or snapshot.equity <= 0
            or snapshot.gross_exposure > 0.01
            or snapshot.ts < now - timedelta(minutes=5)
            or snapshot.ts > now
        ):
            raise RiskControlStateError("A fresh, clean, flat paper reconciliation is required.")
        before = json_safe(self._state_dict(row))
        row.daily_reference_session = self.session_of(now)
        row.daily_reference_equity = row.peak_equity = snapshot.equity
        row.halted, row.halt_reason, row.halted_at, row.halt_details = False, None, None, {}
        row.last_reset_at, row.last_reset_by, row.last_reset_reason = now, actor, text
        row.updated_at = now
        AuditRepository(session).record(
            actor,
            "risk.paper_run_reset",
            now,
            "risk_state",
            row.id,
            {
                "reason": text,
                "previous": before,
                "snapshot_id": snapshot.id,
                "reference_equity": snapshot.equity,
                "kill_switch_unchanged": True,
            },
        )

    def session_of(self, ts: datetime) -> date:
        """The trading day a timestamp belongs to: the latest session that has opened
        (after the close it is still that day, until the next open)."""
        ts = ensure_utc(ts)
        d = self.calendar.local_date(ts)
        if self.calendar.is_session(d) and ts >= self.calendar.session(d).open:
            return d
        return self.calendar.previous_session(d)

    def reset_halt(self, actor: str, reason: str) -> dict[str, Any]:
        """Admin only. Clears the halt and re-bases the references (not the limits)."""
        text = _reason(reason)
        now = self.clock.now()
        with self.db.session() as s:
            row = RiskStateRepository(s).lock(now)
            if not row.halted:
                raise RiskControlStateError("trading is not halted")
            latest = AccountSnapshotRepository(s).latest(self.account_mode)
            previous = {
                "reason": row.halt_reason,
                "halted_at": row.halted_at.isoformat() if row.halted_at else None,
                "details": row.halt_details,
                "peak_equity": row.peak_equity,
            }
            rebased: dict[str, Any] = {}
            if latest is not None and latest.equity > 0:
                session = self.session_of(now)
                row.daily_reference_session = session
                row.daily_reference_equity = latest.equity
                row.peak_equity = latest.equity
                rebased = {
                    "daily_reference_session": session.isoformat(),
                    "daily_reference_equity": latest.equity,
                    "peak_equity": latest.equity,
                    "from_snapshot": latest.id,
                }
            row.halted = False
            row.halt_reason = None
            row.halted_at = None
            row.halt_details = {}
            row.last_reset_at = now
            row.last_reset_by = actor
            row.last_reset_reason = text
            row.updated_at = now
            AuditRepository(s).record(
                actor,
                "risk.halt_reset",
                now,
                "risk_state",
                row.id,
                json_safe({"reason": text, "previous": previous, "rebased": rebased}),
            )
        log.warning("trading halt reset", extra={"actor": actor, "reason": text})
        safe_emit(
            self.events,
            EventKind.RISK_BREACH,
            "Trading halt reset: new entries allowed again",
            f"{actor} reset the trading halt.\nReason: {text}",
            severity=Severity.WARNING,
            details={"actor": actor, "reason": text},
        )
        return {**self.status(), "changed": True}

    def auto_clear_daily_loss_halt(self) -> bool:
        """Paper only: next session, clean pre-open and fresh current reconciliations.

        Unlike an admin reset, this never rebases the drawdown high-water mark.
        """
        if self.account_mode != "paper" or not self.config.autopilot.auto_clear_daily_loss_halt:
            return False
        now = self.clock.now()
        day = self.calendar.local_date(now)
        if not self.calendar.is_session(day):
            return False
        session = self.calendar.session(day)
        if not session.open <= now < session.close:
            return False
        with self.db.session() as s:
            row = RiskStateRepository(s).lock(now)
            if (
                not row.halted
                or row.halt_reason != "daily_loss"
                or row.kill_switch
                or row.halted_at is None
                or self.session_of(row.halted_at) >= day
            ):
                return False
            preopen = s.scalar(
                select(Reconciliation)
                .where(
                    Reconciliation.mode == "paper",
                    Reconciliation.status == "ok",
                    Reconciliation.started_at >= session.open - timedelta(minutes=30),
                    Reconciliation.started_at < session.open,
                    Reconciliation.finished_at <= session.open,
                )
                .order_by(Reconciliation.id.desc())
                .limit(1)
            )
            latest = s.scalar(
                select(Reconciliation)
                .where(Reconciliation.mode == "paper")
                .order_by(Reconciliation.id.desc())
                .limit(1)
            )
            snapshot = AccountSnapshotRepository(s).latest("paper")
            if (
                preopen is None
                or preopen.discrepancies
                or latest is None
                or latest.status != "ok"
                or latest.broker != preopen.broker
                or latest.discrepancies
                or latest.started_at < max(session.open, now - timedelta(minutes=5))
                or latest.snapshot_id is None
                or snapshot is None
                or snapshot.id != latest.snapshot_id
                or snapshot.equity <= 0
                or snapshot.ts < session.open
                or row.peak_equity is None
                or (_loss(row.peak_equity, snapshot.equity) or 0)
                >= self.config.risk.max_drawdown_pct
                or (_loss(snapshot.daily_reference_equity, snapshot.equity) or 0)
                >= self.config.risk.max_daily_loss_pct
            ):
                return False
            reason = (
                f"Next paper session {day}: clean pre-open reconciliation #{preopen.id} "
                f"and current reconciliation #{latest.id}; drawdown reference unchanged."
            )
            row.halted = False
            row.halt_reason = None
            row.halted_at = None
            row.halt_details = {}
            row.last_reset_at = now
            row.last_reset_by = "system"
            row.last_reset_reason = reason
            row.updated_at = now
            AuditRepository(s).record(
                "system",
                "risk.daily_loss_auto_cleared",
                now,
                "risk_state",
                1,
                {"reason": reason, "peak_equity": row.peak_equity},
            )
        safe_emit(
            self.events,
            EventKind.RISK_BREACH,
            "Yesterday's paper daily-loss halt cleared",
            reason,
            severity=Severity.INFO,
            dedup_key=f"daily-halt-reset:paper:{day}",
        )
        return True

    def record_account_snapshot(
        self,
        *,
        equity: float,
        cash: float,
        buying_power: float,
        source: str,
        gross_exposure: float = 0.0,
        positions: int = 0,
        ts: datetime | None = None,
        actor: str = "system",
    ) -> SnapshotResult:
        """Store an equity reading and halt trading if it reaches a loss limit.

        The daily-loss reference is the equity at the previous session's last
        snapshot (or, after an admin reset in this session, the equity at the reset;
        or, with no earlier snapshot, the first one of this session). The drawdown
        reference is the highest equity seen since the last reset.
        """
        for name, value in (
            ("equity", equity),
            ("cash", cash),
            ("buying_power", buying_power),
            ("gross_exposure", gross_exposure),
        ):
            if not math.isfinite(value):
                raise ValueError(f"{name} must be a finite number")
        if buying_power < 0 or gross_exposure < 0 or positions < 0:
            raise ValueError("buying_power, gross_exposure and positions cannot be negative")
        now = self.clock.now()
        ts = ensure_utc(ts or now)
        if ts > now:
            raise ValueError("snapshot timestamp is in the future")
        session = self.session_of(ts)
        with self.db.session() as s:
            row = RiskStateRepository(s).lock(now)
            snaps = AccountSnapshotRepository(s)
            reference = self._daily_reference(snaps, row, session)
            if reference is None:
                reference = equity
            peak = row.peak_equity
            if equity > 0:
                peak = max(peak or equity, equity)
            pf = PortfolioState(
                as_of=ts,
                equity=equity,
                cash=cash,
                buying_power=buying_power,
                start_of_day_equity=reference if reference is not None else math.nan,
                peak_equity=peak if peak is not None else math.nan,
            )
            breach = self.engine.loss_limits(pf)
            triggered = (
                breach
                if breach is not None
                and (
                    not row.halted
                    or (row.halt_reason == "daily_loss" and breach is HaltReason.DRAWDOWN)
                )
                else None
            )
            snap = snaps.add(
                ts=ts,
                session_date=session,
                mode=self.account_mode,
                paper_run_id=active_run_id(
                    s,
                    self.account_mode,
                    source.removeprefix("broker:") if source.startswith("broker:") else None,
                ),
                source=source,
                equity=equity,
                cash=cash,
                buying_power=buying_power,
                gross_exposure=gross_exposure,
                positions=positions,
                daily_reference_equity=reference,
                peak_equity=peak,
                halt_triggered=triggered.value if triggered else None,
                recorded_by=actor,
                recorded_at=now,
            )
            row.peak_equity = peak
            row.updated_at = now
            details: dict[str, Any] = {}
            if triggered is not None:
                ref = reference if triggered is HaltReason.DAILY_LOSS else peak
                limit = (
                    self.config.risk.max_daily_loss_pct
                    if triggered is HaltReason.DAILY_LOSS
                    else self.config.risk.max_drawdown_pct
                )
                details = json_safe(
                    {
                        "equity": equity,
                        "reference_equity": ref,
                        "loss_pct": _loss(ref, equity),
                        "limit_pct": limit,
                        "snapshot_id": snap.id,
                        "session_date": session,
                    }
                )
                row.halted = True
                row.halt_reason = triggered.value
                row.halted_at = now
                row.halt_details = details
                AuditRepository(s).record(
                    actor,
                    "risk.halted",
                    now,
                    "risk_state",
                    row.id,
                    {"reason": triggered.value, **details},
                )
            result = SnapshotResult(
                snapshot_id=snap.id,
                session_date=session,
                equity=equity,
                daily_reference_equity=reference,
                peak_equity=peak,
                daily_loss_pct=_loss(reference, equity),
                drawdown_pct=_loss(peak, equity),
                halt_triggered=triggered,
                halted=row.halted,
                halt_reason=row.halt_reason,
            )
        if triggered is not None:
            log.error(
                "trading halted: loss limit reached",
                extra={"reason": triggered.value, **details},
            )
            name = "daily loss" if triggered is HaltReason.DAILY_LOSS else "drawdown"
            safe_emit(
                self.events,
                EventKind.RISK_BREACH,
                f"Trading halted: {name} limit reached",
                f"The {name} limit was reached; no new positions are opened until an "
                "administrator resets the halt.\n"
                f"Equity: {equity:,.2f}  reference: {details.get('reference_equity')}  "
                f"loss: {100 * (details.get('loss_pct') or 0):.2f}%  "
                f"limit: {100 * details['limit_pct']:.2f}%",
                details={"reason": triggered.value, **details},
                dedup_key=f"halt:{triggered.value}:{session}",
            )
        return result

    def _daily_reference(
        self, snaps: AccountSnapshotRepository, row: RiskState | None, session: date
    ) -> float | None:
        if (
            row is not None
            and row.daily_reference_session == session
            and row.daily_reference_equity
        ):
            return row.daily_reference_equity
        open_ = self.calendar.session(session).open
        earlier = snaps.last_before(self.account_mode, open_) or snaps.first_in_session(
            self.account_mode, session
        )
        return earlier.equity if earlier is not None else None

    def loss_references(self, ts: datetime | None = None) -> tuple[float | None, float | None]:
        """(daily-loss reference, drawdown peak) for the session ``ts`` belongs to,
        exactly as ``record_account_snapshot`` measures them. None when unknown."""
        session = self.session_of(ts or self.clock.now())
        with self.db.session() as s:
            row = RiskStateRepository(s).get()
            reference = self._daily_reference(AccountSnapshotRepository(s), row, session)
            return reference, row.peak_equity if row is not None else None

    # -- market inputs from stored bars ------------------------------------------------

    def _window(self, d: date) -> tuple[datetime, datetime]:
        sched = self.config.schedule
        session = self.calendar.session(d)

        def at(hhmm: str) -> datetime:
            h, m = (int(x) for x in hhmm.split(":"))
            return datetime.combine(d, time(h, m), tzinfo=NY).astimezone(session.open.tzinfo)

        start = max(at(sched.trading_window_start), session.open)
        end = min(at(sched.trading_window_end), session.close)  # early closes shorten it
        return start, end

    def market_state(
        self,
        symbols: Iterable[str],
        submit_at: datetime,
        prices: Mapping[str, PriceSnapshot] | None = None,
    ) -> tuple[MarketState, dict[str, Any]]:
        """Market inputs from stored daily bars available at ``submit_at``.

        Price: a snapshot in ``prices`` (a live quote, already judged fresh or
        stale by the caller) or else the latest stored daily close, judged fresh or
        stale by the data quality rules (``max_daily_bar_age_sessions``).
        Liquidity: average share and dollar volume over
        ``risk.liquidity_lookback_days`` bars (unknown if fewer).
        Correlation: daily close-to-close returns over the last
        ``risk.correlation_lookback_days`` completed sessions (NaN where missing).
        """
        risk = self.config.risk
        submit_at = ensure_utc(submit_at)
        d = self.calendar.local_date(submit_at)
        if self.calendar.is_session(d):
            session = self.calendar.session(d)
            window_start, window_end = self._window(d)
            session_open, session_close = session.open, session.close
        else:
            session_open = session_close = window_start = window_end = None
        last = self.calendar.last_completed_session(submit_at)
        dates: list[date] = [last]
        while len(dates) < risk.correlation_lookback_days:
            dates.append(self.calendar.previous_session(dates[-1]))
        dates.reverse()
        # Enough history for both windows, with a few sessions of slack for gaps.
        first_needed = last
        for _ in range(max(risk.correlation_lookback_days + 1, risk.liquidity_lookback_days) + 5):
            first_needed = self.calendar.previous_session(first_needed)
        start_ts = self.calendar.daily_bar_timestamp(first_needed)
        adj = self.config.data.bar_adjustment
        out: dict[str, SymbolMarket] = {}
        summary: dict[str, Any] = {}
        sectors: dict[str, str] = {}
        with self.db.session() as s:
            instruments, bars = InstrumentRepository(s), BarRepository(s)
            for symbol in sorted(set(symbols)):
                inst = instruments.get(symbol)
                if inst is not None and inst.sector:
                    sectors[symbol] = inst.sector
                frame = (
                    bars.get_frame(inst.id, Timeframe.DAY_1, adj, start=start_ts, as_of=submit_at)
                    if inst is not None
                    else None
                )
                if frame is not None and len(frame) == 0:
                    # Nothing recent: the latest stored bar, however old, so the
                    # decision reports a stale price rather than none at all.
                    frame = bars.get_frame(inst.id, Timeframe.DAY_1, adj, as_of=submit_at, limit=1)
                if frame is None or len(frame) == 0:
                    out[symbol] = SymbolMarket()
                    summary[symbol] = {"price": None, "reason": "no stored daily bars"}
                    continue
                latest_ts = frame.index[-1].to_pydatetime()
                if prices is not None and symbol in prices:
                    price = prices[symbol]
                else:
                    fresh = bar_series_freshness(
                        latest_ts,
                        Timeframe.DAY_1,
                        submit_at,
                        self.calendar,
                        self.config.data.quality,
                    )
                    price = PriceSnapshot(
                        float(frame["close"].iloc[-1]),
                        self.calendar.bar_available_at(latest_ts, Timeframe.DAY_1),
                        "daily_bar",
                        fresh.is_stale,
                        fresh.reason,
                    )
                window = frame.iloc[-risk.liquidity_lookback_days :]
                full = len(window) >= risk.liquidity_lookback_days
                adv = float(window["volume"].mean()) if full else None
                adv_dollar = float((window["close"] * window["volume"]).mean()) if full else None
                closes = {
                    self.calendar.local_date(ts.to_pydatetime()): float(c)
                    for ts, c in zip(frame.index, frame["close"], strict=True)
                }
                returns = np.array(
                    [
                        closes[x] / closes[p] - 1.0
                        if x in closes and (p := self.calendar.previous_session(x)) in closes
                        else math.nan
                        for x in dates
                    ],
                    dtype=float,
                )
                out[symbol] = SymbolMarket(
                    price=price,
                    avg_daily_volume=adv,
                    avg_dollar_volume=adv_dollar,
                    returns=returns,
                )
                summary[symbol] = {
                    "price": price.price,
                    "price_ts": price.ts,
                    "source": price.source,
                    "stale": price.stale,
                    "reason": price.reason,
                    "avg_daily_volume": adv,
                    "avg_dollar_volume": adv_dollar,
                    "returns_observed": int(np.isfinite(returns).sum()),
                }
        market = MarketState(
            submit_at=submit_at,
            session_open=session_open,
            session_close=session_close,
            window_start=window_start,
            window_end=window_end,
            symbols=out,
            return_dates=tuple(dates),
            sectors=sectors,
        )
        info = {
            "submit_at": submit_at,
            "sectors": sectors,
            "session_open": session_open,
            "window_start": window_start,
            "window_end": window_end,
            "return_dates": {"first": dates[0], "last": dates[-1], "count": len(dates)},
            "symbols": summary,
        }
        return market, json_safe(info)

    # -- dry runs ------------------------------------------------------------------------

    def evaluate(
        self, proposal: ProposalInput, portfolio: PortfolioInput, actor: str
    ) -> dict[str, Any]:
        """Evaluate a described order against a described portfolio, stored prices and
        the live controls. Stores the decision with every check; places nothing."""
        now = self.clock.now()
        symbol = normalize_symbol(proposal.symbol)
        holdings = [replace_symbol(h) for h in portfolio.holdings]
        pending = [replace_symbol(p) for p in portfolio.pending]
        symbols = {symbol} | {h.symbol for h in holdings} | {p.symbol for p in pending}
        if len(symbols) > MAX_SYMBOLS:
            raise ValueError(f"at most {MAX_SYMBOLS} symbols per evaluation")
        if len({h.symbol for h in holdings}) != len(holdings):
            raise ValueError("each symbol may appear once in holdings")
        key = proposal.idempotency_key or f"dry-run-{uuid.uuid4().hex}"
        if not 1 <= len(key) <= MAX_KEY:
            raise ValueError(f"idempotency_key must be 1-{MAX_KEY} characters")
        for name, value in (("equity", portfolio.equity), ("cash", portfolio.cash)):
            if not math.isfinite(value):
                raise ValueError(f"{name} must be a finite number")

        market, market_info = self.market_state(symbols, now)
        latest = {s: market.symbol(s).price for s in symbols}
        reference = proposal.reference_price
        if reference is None:
            snap = latest[symbol]
            if snap is None:
                raise ValueError(
                    f"no stored daily bars for {symbol}: ingest data or pass reference_price"
                )
            reference = snap.price

        def mark(h: HoldingInput) -> float:
            if h.market_price is not None:
                return h.market_price
            snap = latest.get(h.symbol)
            return snap.price if snap is not None else h.avg_price

        sod = (
            portfolio.start_of_day_equity
            if portfolio.start_of_day_equity is not None
            else portfolio.equity
        )
        peak = (
            portfolio.peak_equity
            if portfolio.peak_equity is not None
            else max(portfolio.equity, sod)
        )
        state = PortfolioState(
            as_of=now,
            equity=portfolio.equity,
            cash=portfolio.cash,
            buying_power=(
                portfolio.buying_power if portfolio.buying_power is not None else portfolio.cash
            ),
            start_of_day_equity=sod,
            peak_equity=peak,
            holdings={h.symbol: Holding(h.symbol, h.qty, h.avg_price, mark(h)) for h in holdings},
            pending=tuple(
                PendingOrder(p.symbol, p.side, p.intent, p.qty, p.price, p.idempotency_key)
                for p in pending
            ),
            orders_today=portfolio.orders_today,
            used_keys=frozenset(portfolio.used_keys),
        )
        order = OrderProposal(
            symbol=symbol,
            side=proposal.side,
            intent=proposal.intent,
            reference_price=float(reference),
            idempotency_key=key,
            decided_at=now,
            stop=proposal.stop,
            target=proposal.target,
            requested_qty=proposal.requested_qty,
            strategy=proposal.strategy,
        )
        with self.db.session() as s:
            repo = RiskDecisionRepository(s)
            if repo.by_key("dry_run", key) is not None:
                raise DuplicateOrderError(
                    f"idempotency key {key!r} was already evaluated; use a new key"
                )
            controls = self._controls(RiskStateRepository(s).get())
            decision = self.engine.evaluate(order, state, market, controls)
            record = repo.add(
                **self._record_fields(decision, "dry_run", now, actor),
                portfolio=json_safe(_portfolio_info(state)),
                market=market_info,
                controls=json_safe(controls.__dict__),
            )
            AuditRepository(s).record(
                actor,
                "risk.evaluated",
                now,
                "risk_decision",
                record.id,
                {
                    "mode": "dry_run",
                    "symbol": symbol,
                    "side": order.side.value,
                    "intent": order.intent.value,
                    "approved": decision.approved,
                    "approved_qty": decision.approved_qty,
                    "binding_limit": decision.binding_limit,
                },
            )
            return decision_dict(record)

    # -- decisions on real orders (paper or live account) ------------------------------

    def decide(
        self,
        proposal: OrderProposal,
        portfolio: PortfolioState,
        market: MarketState,
        market_info: Mapping[str, Any],
        actor: str = "system",
        *,
        broker: str | None = None,
    ) -> tuple[dict[str, Any], ApprovedOrder | None]:
        """Evaluate a real order proposal against the live controls, store the
        decision (mode ``paper`` or ``live``) with every check, and return a sealed
        approval if, and only if, the engine approved it.

        An idempotency key is decided once per mode: a repeat raises
        ``DuplicateOrderError`` and approves nothing.
        """
        now = self.clock.now()
        with self.db.session() as s:
            repo = RiskDecisionRepository(s)
            if repo.by_key(self.account_mode, proposal.idempotency_key) is not None:
                raise DuplicateOrderError(
                    f"idempotency key {proposal.idempotency_key!r} was already decided"
                )
            controls = self._controls(RiskStateRepository(s).get())
            decision = self.engine.evaluate(proposal, portfolio, market, controls)
            record = repo.add(
                **self._record_fields(decision, self.account_mode, now, actor),
                paper_run_id=active_run_id(s, self.account_mode, broker),
                portfolio=json_safe(_portfolio_info(portfolio)),
                market=json_safe(dict(market_info)),
                controls=json_safe(controls.__dict__),
            )
            AuditRepository(s).record(
                actor,
                "risk.decided",
                now,
                "risk_decision",
                record.id,
                {
                    "mode": self.account_mode,
                    "symbol": proposal.symbol,
                    "side": proposal.side.value,
                    "intent": proposal.intent.value,
                    "strategy": proposal.strategy,
                    "approved": decision.approved,
                    "approved_qty": decision.approved_qty,
                    "binding_limit": decision.binding_limit,
                },
            )
            out = decision_dict(record, include_inputs=False)
            approval = (
                approve(
                    decision,
                    now=now,
                    ttl_seconds=self.config.risk.approval_ttl_seconds,
                    decision_id=record.id,
                )
                if decision.approved
                else None
            )
        return out, approval

    @staticmethod
    def _record_fields(
        decision: RiskDecision, mode: str, now: datetime, actor: str
    ) -> dict[str, Any]:
        p = decision.proposal
        return {
            "mode": mode,
            "idempotency_key": p.idempotency_key,
            "symbol": p.symbol,
            "side": p.side.value,
            "intent": p.intent.value,
            "strategy": p.strategy,
            "signal_id": p.signal_id,
            "reference_price": p.reference_price,
            "stop": p.stop,
            "target": p.target,
            "requested_qty": p.requested_qty,
            "market_price": decision.market_price,
            "approved": decision.approved,
            "approved_qty": decision.approved_qty,
            "binding_limit": decision.binding_limit,
            "failed": decision.failed,
            "checks": json_safe([c.to_dict() for c in decision.checks]),
            "halt": decision.halt.value if decision.halt else None,
            "config_sha256": decision.config_sha256,
            "decided_at": p.decided_at,
            "evaluated_at": now,
            "actor": actor,
        }

    def list_decisions(
        self,
        *,
        mode: str | None = None,
        symbol: str | None = None,
        approved: bool | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        with self.db.session() as s:
            rows = RiskDecisionRepository(s).list(
                mode=mode,
                symbol=normalize_symbol(symbol) if symbol else None,
                approved=approved,
                limit=limit,
                offset=offset,
            )
            return [decision_dict(r, include_inputs=False) for r in rows]

    def get_decision(self, decision_id: int) -> dict[str, Any] | None:
        with self.db.session() as s:
            row = RiskDecisionRepository(s).get(decision_id)
            return decision_dict(row) if row is not None else None


def replace_symbol(item: HoldingInput | PendingInput) -> Any:
    """The same input with a validated, upper-case symbol and checked numbers."""
    symbol = normalize_symbol(item.symbol)
    if isinstance(item, HoldingInput):
        if item.qty == 0:
            raise ValueError(f"holding {symbol}: qty cannot be zero")
        for v in (item.avg_price, item.market_price):
            if v is not None and not (math.isfinite(v) and v > 0):
                raise ValueError(f"holding {symbol}: prices must be positive")
    else:
        if item.qty <= 0 or not (math.isfinite(item.price) and item.price > 0):
            raise ValueError(f"pending order {symbol}: qty and price must be positive")
    return replace(item, symbol=symbol)


def _portfolio_info(pf: PortfolioState) -> dict[str, Any]:
    return {
        "equity": pf.equity,
        "cash": pf.cash,
        "buying_power": pf.buying_power,
        "start_of_day_equity": pf.start_of_day_equity,
        "peak_equity": pf.peak_equity,
        "gross_exposure": pf.gross_exposure,
        "holdings": [
            {
                "symbol": h.symbol,
                "qty": h.qty,
                "avg_price": h.avg_price,
                "market_price": h.market_price,
            }
            for h in pf.holdings.values()
        ],
        "pending": [
            {
                "symbol": o.symbol,
                "side": o.side,
                "intent": o.intent,
                "qty": o.qty,
                "price": o.price,
                "idempotency_key": o.idempotency_key,
            }
            for o in pf.pending
        ],
        "orders_today": pf.orders_today,
        "used_keys": sorted(pf.used_keys),
    }


def decision_dict(row: RiskDecisionRecord, include_inputs: bool = True) -> dict[str, Any]:
    out: dict[str, Any] = {
        "id": row.id,
        "mode": row.mode,
        "idempotency_key": row.idempotency_key,
        "symbol": row.symbol,
        "side": row.side,
        "intent": row.intent,
        "strategy": row.strategy,
        "signal_id": row.signal_id,
        "reference_price": row.reference_price,
        "stop": row.stop,
        "target": row.target,
        "requested_qty": row.requested_qty,
        "market_price": row.market_price,
        "approved": row.approved,
        "approved_qty": row.approved_qty,
        "binding_limit": row.binding_limit,
        "failed": list(row.failed or []),
        "halt": row.halt,
        "config_sha256": row.config_sha256,
        "decided_at": row.decided_at.isoformat(),
        "evaluated_at": row.evaluated_at.isoformat(),
        "actor": row.actor,
    }
    if include_inputs:
        out["checks"] = list(row.checks or [])
        out["portfolio"] = row.portfolio or {}
        out["market"] = row.market or {}
        out["controls"] = row.controls or {}
    return out
