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
from backend.database.models import AccountSnapshot, RiskDecisionRecord, Trade
from backend.database.repositories.risk import RiskStateRepository
from backend.database.repositories.system import AuditRepository
from backend.database.repositories.trading import (
    DailyReportRepository,
    OrderRepository,
    ReconciliationRepository,
    TradeRepository,
)
from backend.database.session import Database
from backend.risk.service import json_safe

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
    ):
        self.db = db
        self.trading = trading
        self.clock = clock
        self.calendar = calendar
        self.mode = mode

    def _day(self, d: date) -> tuple[datetime, datetime]:
        start = ensure_utc(datetime.combine(d, dtime(0, 0), tzinfo=NY))
        end = ensure_utc(datetime.combine(d + timedelta(days=1), dtime(0, 0), tzinfo=NY))
        return start, end

    def build(self, session_date: date) -> dict[str, Any]:
        start, end = self._day(session_date)
        with self.db.session() as s:
            snaps = list(
                s.scalars(
                    select(AccountSnapshot)
                    .where(
                        AccountSnapshot.mode == self.mode,
                        AccountSnapshot.session_date == session_date,
                    )
                    .order_by(AccountSnapshot.ts, AccountSnapshot.id)
                )
            )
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
            closed = trades.closed_between(self.mode, start, end)
            opened = list(
                s.scalars(
                    select(Trade).where(
                        Trade.mode == self.mode, Trade.entry_at >= start, Trade.entry_at < end
                    )
                )
            )
            pnl = [t.realized_pnl for t in closed if t.realized_pnl is not None]
            orders = OrderRepository(s).created_between(self.mode, start, end)
            decisions = list(
                s.scalars(
                    select(RiskDecisionRecord).where(
                        RiskDecisionRecord.mode == self.mode,
                        RiskDecisionRecord.evaluated_at >= start,
                        RiskDecisionRecord.evaluated_at < end,
                    )
                )
            )
            recs = ReconciliationRepository(s).between(self.mode, start, end)
            kinds: Counter[str] = Counter()
            for r in recs:
                kinds.update(d["kind"] for d in r.discrepancies)
            latest = recs[-1] if recs else None
            state = RiskStateRepository(s).get()
            report = {
                "session_date": session_date,
                "mode": self.mode,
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
                    "still_open": len(trades.open(self.mode)),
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
        return json_safe(report)

    def generate(self, session_date: date, triggered_by: str = "system") -> dict[str, Any]:
        report = self.build(session_date)
        now = self.clock.now()
        with self.db.session() as s:
            row = DailyReportRepository(s).upsert(self.mode, session_date, report, now)
            AuditRepository(s).record(
                triggered_by,
                "trading.daily_report",
                now,
                "daily_report",
                row.id,
                {"session_date": session_date.isoformat(), "mode": self.mode},
            )
        return report

    def get(self, session_date: date) -> dict[str, Any] | None:
        with self.db.session() as s:
            row = DailyReportRepository(s).get(self.mode, session_date)
            return dict(row.report) if row is not None else None

    def list(self, limit: int = 30, offset: int = 0) -> list[dict[str, Any]]:
        with self.db.session() as s:
            rows = DailyReportRepository(s).list(mode=self.mode, limit=limit, offset=offset)
            return [
                {
                    "session_date": r.session_date.isoformat(),
                    "updated_at": r.updated_at.isoformat(),
                    "realized_pnl": (r.report.get("trades") or {}).get("realized_pnl"),
                    "orders": (r.report.get("orders") or {}).get("total"),
                }
                for r in rows
            ]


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
    lines += ["", report["disclaimer"]]
    return "\n".join(lines)
