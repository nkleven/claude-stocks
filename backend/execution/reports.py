"""The daily trading report: what happened in one session, from stored records
only (account snapshots, orders, trades, risk decisions, reconciliations).
Nothing is estimated: a value that is not known is reported as null."""

from __future__ import annotations

from collections import Counter
from datetime import date, datetime, timedelta
from datetime import time as dtime
from typing import Any

from sqlalchemy import select

from backend.core.calendar import NY, TradingCalendar
from backend.core.clock import Clock, ensure_utc
from backend.core.config import LoadedTradingConfig
from backend.core.provenance import json_document as json_safe
from backend.database.models import AccountSnapshot, Order, RiskDecisionRecord, Trade
from backend.database.repositories.paper_runs import RunScope, resolve_scope
from backend.database.repositories.risk import RiskStateRepository
from backend.database.repositories.system import AuditRepository
from backend.database.repositories.trading import (
    DailyReportRepository,
    OrderRepository,
    ReconciliationRepository,
    TradeRepository,
)
from backend.database.session import Database
from backend.execution.digest import PaperDigest

DISCLAIMER = (
    "Paper trading uses simulated fills at the broker; results do not predict live "
    "results. Nothing in this report is investment advice or a promise of returns."
)


def _trade(t: Trade) -> dict[str, Any]:
    return {
        "id": t.id,
        "symbol": t.symbol,
        "strategy": t.strategy,
        "direction": t.direction,
        "qty": t.qty,
        "entry_price": t.entry_price,
        "entry_at": t.entry_at,
        "exit_price": t.exit_price,
        "exit_at": t.exit_at,
        "exit_reason": t.exit_reason,
        "realized_pnl": t.realized_pnl,
    }


class DailyReporter:
    def __init__(
        self,
        db: Database,
        trading: LoadedTradingConfig,
        clock: Clock,
        calendar: TradingCalendar,
        mode: str,
        *,
        broker: str | None = None,
    ):
        self.db = db
        self.trading = trading
        self.clock = clock
        self.calendar = calendar
        self.mode = mode
        self.broker = broker

    def scope(self, s, run_id: int | None = None) -> RunScope | None:
        return resolve_scope(s, self.broker, run_id) if self.mode == "paper" else None

    def _snapshots(self, s, first: date, last: date, scope: RunScope | None):
        q = select(AccountSnapshot).where(
            AccountSnapshot.mode == self.mode,
            AccountSnapshot.session_date >= first,
            AccountSnapshot.session_date <= last,
        )
        if scope is not None:
            q = q.where(scope.clause(AccountSnapshot.paper_run_id))
            if scope.broker is not None:
                q = q.where(AccountSnapshot.source == f"broker:{scope.broker}")
        return list(s.scalars(q.order_by(AccountSnapshot.ts, AccountSnapshot.id)))

    def _opened(self, s, start: datetime, end: datetime, scope: RunScope | None):
        q = select(Trade).where(
            Trade.mode == self.mode,
            Trade.entry_at >= start,
            Trade.entry_at < end,
        )
        if scope is not None:
            q = q.where(scope.clause(Trade.paper_run_id))
            if scope.broker is not None:
                q = q.where(
                    Trade.entry_order_id.in_(select(Order.id).where(Order.broker == scope.broker))
                )
        return list(s.scalars(q))

    def _decisions(self, s, start: datetime, end: datetime, scope: RunScope | None):
        q = select(RiskDecisionRecord).where(
            RiskDecisionRecord.mode == self.mode,
            RiskDecisionRecord.evaluated_at >= start,
            RiskDecisionRecord.evaluated_at < end,
        )
        if scope is not None:
            q = q.where(scope.clause(RiskDecisionRecord.paper_run_id))
        return list(s.scalars(q))

    def _day(self, d: date) -> tuple[datetime, datetime]:
        start = ensure_utc(datetime.combine(d, dtime(0, 0), tzinfo=NY))
        end = ensure_utc(datetime.combine(d + timedelta(days=1), dtime(0, 0), tzinfo=NY))
        return start, end

    def build(self, session_date: date, *, run_id: int | None = None) -> dict[str, Any]:
        start, end = self._day(session_date)
        with self.db.session() as s:
            scope = self.scope(s, run_id)
            snaps = self._snapshots(s, session_date, session_date, scope)
            account: dict[str, Any] | None = None
            if snaps:
                first, last = snaps[0], snaps[-1]
                ref = last.daily_reference_equity
                account = {
                    "snapshots": len(snaps),
                    "first_equity": first.equity,
                    "last_equity": last.equity,
                    "last_snapshot_at": last.ts,
                    "daily_reference_equity": ref,
                    "change": (last.equity - ref) if ref else None,
                    "change_pct": ((last.equity - ref) / ref) if ref else None,
                    "peak_equity": last.peak_equity,
                    "drawdown_pct": (
                        (last.peak_equity - last.equity) / last.peak_equity
                        if last.peak_equity
                        else None
                    ),
                    "cash": last.cash,
                    "positions": last.positions,
                    "halts_triggered": [x.halt_triggered for x in snaps if x.halt_triggered],
                }
            trades = TradeRepository(s)
            closed = trades.closed_between(self.mode, start, end, scope)
            opened = self._opened(s, start, end, scope)
            pnl = [t.realized_pnl for t in closed if t.realized_pnl is not None]
            orders = OrderRepository(s).created_between(self.mode, start, end, scope)
            decisions = self._decisions(s, start, end, scope)
            recs = ReconciliationRepository(s).between(self.mode, start, end, scope)
            kinds: Counter[str] = Counter()
            for r in recs:
                kinds.update(d["kind"] for d in r.discrepancies)
            latest = recs[-1] if recs else None
            state = RiskStateRepository(s).get()
            report = {
                "session_date": session_date,
                "mode": self.mode,
                "paper_run": {**scope.document(), "report_key": scope.report_key}
                if scope
                else None,
                "generated_at": self.clock.now(),
                "config_sha256": self.trading.sha256,
                "account": account,
                "trades": {
                    "opened": [_trade(t) for t in opened],
                    "closed": [_trade(t) for t in closed],
                    "realized_pnl": sum(pnl) if pnl else 0.0,
                    "closed_without_price": sum(1 for t in closed if t.realized_pnl is None),
                    "winners": sum(1 for x in pnl if x > 0),
                    "losers": sum(1 for x in pnl if x < 0),
                    "exit_reasons": dict(Counter(t.exit_reason for t in closed)),
                    "still_open": len(trades.open(self.mode, scope=scope)),
                },
                "orders": {
                    "total": len(orders),
                    "by_status": dict(Counter(o.status for o in orders)),
                    "by_leg": dict(Counter(o.leg for o in orders)),
                },
                "risk_decisions": {
                    "total": len(decisions),
                    "approved": sum(1 for d in decisions if d.approved),
                    "rejected": sum(1 for d in decisions if not d.approved),
                    "rejections_by_limit": dict(
                        Counter(d.binding_limit for d in decisions if not d.approved)
                    ),
                },
                "reconciliations": {
                    "runs": len(recs),
                    "failed": sum(1 for r in recs if r.status == "failed"),
                    "discrepancies_by_kind": dict(kinds),
                    "latest_status": latest.status if latest else None,
                    "latest_discrepancies": latest.discrepancies if latest else [],
                    "positions": latest.positions if latest else [],
                },
                "controls": {
                    "kill_switch": bool(state and state.kill_switch),
                    "halted": bool(state and state.halted),
                    "halt_reason": state.halt_reason if state else None,
                },
                "disclaimer": DISCLAIMER,
            }
        if self.mode == "paper" and scope is not None:
            report["operator_digest"] = PaperDigest(
                self.db, self.trading, self.clock, self.calendar, self.broker
            ).build(session_date, session_date, scope, snaps, opened, closed)
        return json_safe(report)

    def generate(self, session_date: date, triggered_by: str = "system") -> dict[str, Any]:
        report = self.build(session_date)
        now = self.clock.now()
        with self.db.session() as s:
            row = DailyReportRepository(s).upsert(
                self.mode,
                session_date,
                report,
                now,
                (report.get("paper_run") or {}).get("report_key", 0),
                broker=(report.get("paper_run") or {}).get("broker") or "",
            )
            AuditRepository(s).record(
                "system" if triggered_by == "worker" else triggered_by,
                "trading.daily_report",
                now,
                "daily_report",
                row.id,
                {
                    "session_date": session_date.isoformat(),
                    "mode": self.mode,
                    "broker": row.broker or None,
                    "paper_run_id": row.paper_run_id,
                    "reason": "Generate the session's stored paper trading report."
                    if self.mode == "paper"
                    else "Generate the session's trading report.",
                },
            )
        return report

    def get(self, session_date: date, *, run_id: int | None = None) -> dict[str, Any] | None:
        with self.db.session() as s:
            scope = self.scope(s, run_id)
            row = DailyReportRepository(s).get(
                self.mode,
                session_date,
                scope.report_key if scope else 0,
                broker=(scope.broker or "") if scope else "",
            )
            return dict(row.report) if row is not None else None

    def list(
        self,
        limit: int = 30,
        offset: int = 0,
        *,
        run_id: int | None = None,
    ) -> list[dict[str, Any]]:
        with self.db.session() as s:
            scope = self.scope(s, run_id)
            rows = DailyReportRepository(s).list(
                mode=self.mode,
                limit=limit,
                offset=offset,
                paper_run_id=scope.report_key if scope else 0,
                broker=(scope.broker or "") if scope else "",
            )
            return [
                {
                    "session_date": r.session_date.isoformat(),
                    "updated_at": r.updated_at.isoformat(),
                    "realized_pnl": (r.report.get("trades") or {}).get("realized_pnl"),
                    "orders": (r.report.get("orders") or {}).get("total"),
                }
                for r in rows
            ]


def period_bounds(kind: str, d: date) -> tuple[date, date]:
    """Calendar bounds (inclusive) of the ISO week or month containing ``d``."""
    if kind == "weekly":
        start = d - timedelta(days=d.weekday())
        return start, start + timedelta(days=6)
    if kind == "monthly":
        start = d.replace(day=1)
        nxt = (start + timedelta(days=32)).replace(day=1)
        return start, nxt - timedelta(days=1)
    raise ValueError("period must be weekly or monthly")


def _trade_stats(closed: list[Trade]) -> dict[str, Any]:
    pnl = [t.realized_pnl for t in closed if t.realized_pnl is not None]
    wins = [x for x in pnl if x > 0]
    losses = [x for x in pnl if x < 0]
    by_strategy: dict[str, dict[str, Any]] = {}
    for t in closed:
        row = by_strategy.setdefault(t.strategy or "manual", {"closed": 0, "realized_pnl": 0.0})
        row["closed"] += 1
        row["realized_pnl"] += t.realized_pnl or 0.0
    return {
        "closed": len(closed),
        "closed_without_price": len(closed) - len(pnl),
        "realized_pnl": sum(pnl) if pnl else 0.0,
        "winners": len(wins),
        "losers": len(losses),
        # Ratios are null when undefined rather than a misleading 0 or infinity.
        "win_rate": len(wins) / len(pnl) if pnl else None,
        "average_win": sum(wins) / len(wins) if wins else None,
        "average_loss": sum(losses) / len(losses) if losses else None,
        "profit_factor": sum(wins) / -sum(losses) if wins and losses else None,
        "expectancy": sum(pnl) / len(pnl) if pnl else None,
        "by_strategy": by_strategy,
        "exit_reasons": dict(Counter(t.exit_reason for t in closed)),
    }


class PeriodReporter:
    """Weekly and monthly reports, built on demand from the stored records of one
    account mode. Not combined with any other mode or with backtests."""

    def __init__(self, daily: DailyReporter):
        self.daily = daily

    def build(self, kind: str, d: date, *, run_id: int | None = None) -> dict[str, Any]:
        first, last = period_bounds(kind, d)
        start, _ = self.daily._day(first)
        _, end = self.daily._day(last)
        mode = self.daily.mode
        with self.daily.db.session() as s:
            scope = self.daily.scope(s, run_id)
            snaps = self.daily._snapshots(s, first, last, scope)
            account: dict[str, Any] | None = None
            if snaps:
                peak, max_dd = snaps[0].equity, 0.0
                for x in snaps:
                    peak = max(peak, x.equity)
                    if peak > 0:
                        max_dd = max(max_dd, (peak - x.equity) / peak)
                begin, final = snaps[0].equity, snaps[-1].equity
                account = {
                    "snapshots": len(snaps),
                    "sessions_with_snapshots": len({x.session_date for x in snaps}),
                    "start_equity": begin,
                    "end_equity": final,
                    "change": final - begin,
                    "change_pct": (final - begin) / begin if begin else None,
                    "max_drawdown_in_period_pct": max_dd,
                    "halts_triggered": [x.halt_triggered for x in snaps if x.halt_triggered],
                }
            closed = TradeRepository(s).closed_between(mode, start, end, scope)
            opened = self.daily._opened(s, start, end, scope)
            orders = OrderRepository(s).created_between(mode, start, end, scope)
            decisions = self.daily._decisions(s, start, end, scope)
            recs = ReconciliationRepository(s).between(mode, start, end, scope)
            emergencies = AuditRepository(s).count_action_between(
                "risk.emergency_procedure", start, end
            )
            report = {
                "period": kind,
                "start_date": first,
                "end_date": last,
                "sessions": len(self.daily.calendar.sessions(first, last)),
                "mode": mode,
                "paper_run": scope.document() if scope else None,
                "generated_at": self.daily.clock.now(),
                "config_sha256": self.daily.trading.sha256,
                "account": account,
                "trades": {"opened": len(opened), **_trade_stats(closed)},
                "orders": {
                    "total": len(orders),
                    "by_status": dict(Counter(o.status for o in orders)),
                },
                "risk_decisions": {
                    "total": len(decisions),
                    "approved": sum(1 for x in decisions if x.approved),
                    "rejected": sum(1 for x in decisions if not x.approved),
                    "rejections_by_limit": dict(
                        Counter(x.binding_limit for x in decisions if not x.approved)
                    ),
                },
                "reconciliations": {
                    "runs": len(recs),
                    "failed": sum(1 for r in recs if r.status == "failed"),
                    "with_discrepancies": sum(1 for r in recs if r.discrepancies),
                },
                "emergency_procedures": emergencies,
                "emergency_procedures_scope": "System-wide operational audit count, "
                "not paper-run performance.",
                "disclaimer": DISCLAIMER,
            }
        if mode == "paper" and scope is not None:
            report["operator_digest"] = PaperDigest(
                self.daily.db,
                self.daily.trading,
                self.daily.clock,
                self.daily.calendar,
                self.daily.broker,
            ).build(first, last, scope, snaps, opened, closed)
        return json_safe(report)


def period_summary_text(report: dict[str, Any]) -> str:
    """Plain-text weekly or monthly summary for e-mail."""
    account = report.get("account")
    trades = report["trades"]
    title = "Week" if report["period"] == "weekly" else "Month"
    lines = [
        f"{title} {report['start_date']} to {report['end_date']} ({report['mode']} mode, "
        f"{report['sessions']} sessions)",
        "",
    ]
    if account:
        pct = account.get("change_pct")
        lines.append(
            f"Equity: {_money(account['start_equity'])} -> {_money(account['end_equity'])}"
            + (f" ({100 * pct:+.2f}%)" if isinstance(pct, int | float) else "")
            + f"; max drawdown in period {100 * account['max_drawdown_in_period_pct']:.2f}%"
        )
    else:
        lines.append("Equity: no account snapshots recorded in this period")
    win_rate = trades["win_rate"]
    lines += [
        f"Trades: {trades['opened']} opened, {trades['closed']} closed; realized P&L "
        f"{_money(trades['realized_pnl'])}; win rate "
        + (f"{100 * win_rate:.0f}%" if win_rate is not None else "n/a")
        + f"; expectancy {_money(trades['expectancy'])} per trade",
        f"Orders: {report['orders']['total']}; risk decisions "
        f"{report['risk_decisions']['approved']} approved / "
        f"{report['risk_decisions']['rejected']} rejected",
        f"Reconciliations: {report['reconciliations']['runs']} runs, "
        f"{report['reconciliations']['failed']} failed; emergency procedures "
        f"{report['emergency_procedures']}",
    ]
    for name, row in sorted(trades["by_strategy"].items()):
        lines.append(f"  {name}: {row['closed']} closed, {_money(row['realized_pnl'])}")
    rejected = report["risk_decisions"]["rejections_by_limit"]
    if rejected:
        lines.append(
            "Rejected decisions by check: "
            + ", ".join(
                f"{(name or 'unrecorded').replace('_', ' ')}: {count}"
                for name, count in rejected.items()
            )
        )
    lines += ["", *(report.get("operator_digest") or {}).get("lines", []), "", report["disclaimer"]]
    return "\n".join(lines)


def _money(value: Any) -> str:
    return f"{value:,.2f}" if isinstance(value, int | float) else "n/a"


def summary_text(report: dict[str, Any]) -> str:
    """Plain-text daily summary for e-mail, from a stored report only."""
    account = report.get("account")
    trades = report["trades"]
    orders = report["orders"]
    decisions = report["risk_decisions"]
    recs = report["reconciliations"]
    controls = report["controls"]
    lines = [f"Session {report['session_date']} ({report['mode']} mode)", ""]
    if account:
        pct = account.get("change_pct")
        lines.append(
            f"Equity: {_money(account['last_equity'])} (change {_money(account.get('change'))}"
            + (f", {100 * pct:+.2f}%" if isinstance(pct, int | float) else "")
            + f"); cash {_money(account['cash'])}; positions {account['positions']}"
        )
    else:
        lines.append("Equity: no account snapshot recorded for this session")
    lines += [
        f"Trades: {len(trades['opened'])} opened, {len(trades['closed'])} closed "
        f"({trades['winners']} winners, {trades['losers']} losers); realized P&L "
        f"{_money(trades['realized_pnl'])}; {trades['still_open']} still open",
        f"Orders: {orders['total']} ({
            ', '.join(f'{k} {v}' for k, v in orders['by_status'].items()) or 'none'
        })",
        f"Risk decisions: {decisions['approved']} approved, {decisions['rejected']} rejected",
        f"Reconciliations: {recs['runs']} runs, {recs['failed']} failed; latest "
        f"{recs['latest_status'] or 'n/a'}",
        f"Controls: kill switch {'ON' if controls['kill_switch'] else 'off'}; "
        f"halted {'YES (' + str(controls['halt_reason']) + ')' if controls['halted'] else 'no'}",
    ]
    for t in trades["closed"]:
        pnl = t.get("realized_pnl")
        lines.append(
            f"  closed {t['symbol']} x{t['qty']} ({t.get('exit_reason')}): "
            + (_money(pnl) if pnl is not None else "no exit price")
        )
    if decisions["rejections_by_limit"]:
        lines.append(
            "Rejected decisions by check: "
            + ", ".join(
                f"{(name or 'unrecorded').replace('_', ' ')}: {count}"
                for name, count in decisions["rejections_by_limit"].items()
            )
        )
    lines += ["", *(report.get("operator_digest") or {}).get("lines", []), "", report["disclaimer"]]
    return "\n".join(lines)
