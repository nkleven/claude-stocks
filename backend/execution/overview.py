"""Stored, account-scoped operator evidence. No network reads or trading actions."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import func, or_, select

from backend.core.calendar import TradingCalendar
from backend.core.clock import Clock
from backend.core.config import LoadedTradingConfig
from backend.core.enums import OrderStatus, Timeframe
from backend.core.provenance import is_synthetic, json_safe
from backend.database.models import (
    AccountSnapshot,
    Instrument,
    Notification,
    Order,
    PaperRun,
    PriceBar,
    Reconciliation,
    RiskDecisionRecord,
    ScannerCandidate,
    Trade,
    WorkerRun,
)
from backend.database.repositories.paper_runs import active_run_id
from backend.database.session import Database
from backend.execution.schedule import WorkerSchedule
from backend.risk.models import Holding

WORKING = tuple(status.value for status in OrderStatus if status.is_open)


def recorded_protective_stop(position: dict[str, Any], orders: list[Order]) -> float | None:
    qty = float(position["qty"])
    stops = [
        order.stop_price
        for order in orders
        if order.symbol == position["symbol"]
        and order.leg == "stop_loss"
        and order.broker_order_id is not None
        and order.status in ("submitted", "partially_filled")
        and order.broker_status != "pending_cancel"
        and order.side == ("sell" if qty > 0 else "buy")
        and order.qty - order.filled_qty >= abs(qty)
        and order.stop_price is not None
    ]
    return min(stops) if qty > 0 and stops else max(stops) if stops else None


class OperatorOverview:
    def __init__(
        self,
        db: Database,
        trading: LoadedTradingConfig,
        clock: Clock,
        calendar: TradingCalendar,
        mode: str,
        broker: str | None,
    ):
        self.db, self.trading, self.clock = db, trading, clock
        self.calendar, self.mode, self.broker = calendar, mode, broker
        self.schedule = WorkerSchedule(db, trading.config, calendar, mode)

    def build(self) -> dict[str, Any]:
        now = self.clock.now()
        day = self.calendar.local_date(now)
        start = self.schedule.at(day, "00:00")
        cfg = self.trading.config
        with self.db.session() as s:
            run_id = active_run_id(s, self.mode, self.broker)
            run = s.get(PaperRun, run_id) if run_id is not None else None
            result: dict[str, Any] = {
                "mode": self.mode,
                "generated_at": now,
                "paper_run": None,
                "account": None,
                "equity": [],
                "activity": [],
                "timeline": [],
                "benchmark_synthetic": False,
                "validation": {
                    "days": 0,
                    "target_days": cfg.paper_trading.validation.min_calendar_days,
                    "closed_trades": 0,
                    "target_trades": cfg.paper_trading.validation.target_closed_trades,
                    "counts_for_validation": False,
                },
            }
            if self.mode != "paper" or run is None:
                return result
            result["paper_run"] = {
                "id": run.id,
                "label": run.label,
                "broker": run.broker,
                "started_at": run.started_at,
                "simulated": run.broker == "simulated",
            }
            snapshots = select(AccountSnapshot).where(
                AccountSnapshot.mode == "paper",
                AccountSnapshot.paper_run_id == run.id,
                AccountSnapshot.source == f"broker:{run.broker}",
                AccountSnapshot.ts <= now,
            )
            first = s.scalar(snapshots.order_by(AccountSnapshot.ts, AccountSnapshot.id).limit(1))
            ranked = snapshots.with_only_columns(
                AccountSnapshot.id,
                func.row_number()
                .over(
                    partition_by=AccountSnapshot.session_date,
                    order_by=(AccountSnapshot.ts.desc(), AccountSnapshot.id.desc()),
                )
                .label("position"),
            ).subquery()
            daily = list(
                s.scalars(
                    select(AccountSnapshot)
                    .where(
                        AccountSnapshot.id.in_(select(ranked.c.id).where(ranked.c.position == 1))
                    )
                    .order_by(AccountSnapshot.ts, AccountSnapshot.id)
                )
            )
            if first is not None and daily:
                points = [first, *[point for point in daily if point.id != first.id]]
                chart, synthetic = self.equity_curve(s, points)
                last = daily[-1]
                rec = s.scalar(
                    select(Reconciliation)
                    .where(
                        Reconciliation.mode == "paper",
                        Reconciliation.broker == run.broker,
                        Reconciliation.paper_run_id == run.id,
                        Reconciliation.status == "ok",
                        Reconciliation.snapshot_id == last.id,
                    )
                    .order_by(Reconciliation.id.desc())
                    .limit(1)
                )
                orders = list(
                    s.scalars(
                        select(Order).where(
                            Order.mode == "paper",
                            Order.broker == run.broker,
                            Order.paper_run_id == run.id,
                            Order.status.in_(WORKING),
                        )
                    )
                )
                reference_prices = {
                    row.id: row.reference_price
                    for row in s.scalars(
                        select(RiskDecisionRecord).where(
                            RiskDecisionRecord.id.in_([order.decision_id for order in orders])
                        )
                    )
                }
                risk, unknown = self.open_risk(
                    rec.positions if rec else None, orders, reference_prices
                )
                budget = last.equity * cfg.risk.max_portfolio_risk_pct
                reference = last.daily_reference_equity
                total_return = last.equity / first.equity - 1 if first.equity > 0 else None
                spy_return = (
                    chart[-1]["benchmark_equity"] / first.equity - 1
                    if chart[-1]["benchmark_equity"] is not None and first.equity > 0
                    else None
                )
                result.update(
                    equity=chart,
                    benchmark_synthetic=synthetic,
                    account={
                        "as_of": last.ts,
                        "equity": last.equity,
                        "today_pnl": last.equity - reference
                        if reference is not None and last.session_date == day
                        else None,
                        "total_pnl": last.equity - first.equity,
                        "total_return_pct": total_return,
                        "spy_return_pct": spy_return,
                        "excess_return_pct": total_return - spy_return
                        if total_return is not None and spy_return is not None
                        else None,
                        "positions": last.positions,
                        "positions_limit": cfg.risk.max_open_positions,
                        "open_risk": risk,
                        "open_risk_limit": budget,
                        "open_risk_fraction": risk / budget
                        if risk is not None and budget > 0
                        else None,
                        "unknown_risk_symbols": unknown,
                    },
                )
                if run.broker != "simulated":
                    result["validation"].update(
                        days=(last.ts - first.ts).days,
                        counts_for_validation=True,
                        closed_trades=s.scalar(
                            select(func.count())
                            .select_from(Trade)
                            .join(Order, Order.id == Trade.entry_order_id)
                            .where(
                                Trade.mode == "paper",
                                Trade.paper_run_id == run.id,
                                Order.broker == run.broker,
                                Trade.status == "closed",
                                Trade.exit_price.is_not(None),
                                Trade.closed_at <= now,
                            )
                        )
                        or 0,
                    )
            runs = list(
                s.scalars(
                    select(WorkerRun)
                    .where(
                        WorkerRun.mode == "paper",
                        WorkerRun.paper_run_id == run.id,
                        WorkerRun.broker == run.broker,
                        WorkerRun.slot >= start,
                        WorkerRun.slot < self.schedule.at(day + timedelta(days=1), "00:00"),
                    )
                    .order_by(WorkerRun.id)
                )
            )
            result["timeline"] = self._timeline(now, runs, run.started_at)
            result["activity"] = self._activity(s, run, max(start, run.started_at), now)
            return json_safe(result)

    def equity_curve(
        self, s, snapshots: list[AccountSnapshot]
    ) -> tuple[list[dict[str, Any]], bool]:
        first = snapshots[0]
        baseline_day = self.calendar.last_completed_session(first.ts)
        bars = list(
            s.scalars(
                select(PriceBar)
                .join(Instrument)
                .where(
                    Instrument.symbol == "SPY",
                    PriceBar.timeframe == Timeframe.DAY_1.value,
                    PriceBar.adjustment == self.trading.config.data.bar_adjustment.value,
                    PriceBar.ts >= self.calendar.daily_bar_timestamp(baseline_day),
                    PriceBar.available_at <= snapshots[-1].ts,
                )
                .order_by(PriceBar.ts)
            )
        )
        by_day = {self.calendar.local_date(bar.ts): bar for bar in bars}

        def close_at(at: datetime) -> float | None:
            bar = by_day.get(self.calendar.last_completed_session(at))
            return (
                float(bar.close)
                if bar is not None and bar.available_at <= at and bar.close > 0
                else None
            )

        baseline = close_at(first.ts)
        peak = first.equity
        curve = []
        for point in snapshots:
            peak = max(peak, point.equity, point.peak_equity or point.equity)
            close = close_at(point.ts)
            curve.append(
                {
                    "ts": point.ts,
                    "equity": point.equity,
                    "drawdown_pct": (peak - point.equity) / peak if peak > 0 else None,
                    "peak_equity": peak,
                    "benchmark_equity": first.equity * close / baseline
                    if close is not None and baseline is not None
                    else None,
                }
            )
        return curve, is_synthetic({bar.provider: 1 for bar in bars})

    @staticmethod
    def open_risk(
        positions: list[dict[str, Any]] | None,
        orders: list[Order],
        reference_prices: dict[int, float] | None = None,
    ) -> tuple[float | None, list[str]]:
        if positions is None:
            return None, []
        total, unknown = 0.0, []
        for position in positions:
            symbol = position["symbol"]
            qty, price = float(position["qty"]), position.get("market_price")
            if qty == 0:
                continue
            if price is None or not qty.is_integer():
                return None, [symbol]
            stop = recorded_protective_stop(position, orders)
            holding = Holding(symbol, int(qty), float(position["avg_entry_price"]), price, stop)
            risk = holding.open_risk
            if risk is None:
                unknown.append(symbol)
            total += risk if risk is not None else holding.market_value
        for order in orders:
            if order.leg != "entry" or order.intent != "open":
                continue
            qty = order.qty - order.filled_qty
            if qty <= 0:
                continue
            if order.status in ("pending_submit", "unknown"):
                return None, [*unknown, order.symbol]
            price = (
                reference_prices.get(order.decision_id)
                if reference_prices is not None and order.decision_id is not None
                else None
            )
            price = price or order.filled_avg_price or order.limit_price
            if price is None:
                return None, [*unknown, order.symbol]
            holding = Holding(order.symbol, qty, price, price, order.stop_price)
            risk = holding.open_risk
            if risk is None:
                unknown.append(order.symbol)
            total += risk if risk is not None else holding.market_value
        return total, sorted(set(unknown))

    def _timeline(
        self, now: datetime, runs: list[WorkerRun], not_before: datetime
    ) -> list[dict[str, Any]]:
        day = self.calendar.local_date(now)
        slots: dict[tuple[str, datetime], datetime] = {}
        start, end = self.schedule.window(day)
        if start is not None and end is not None:
            step = timedelta(minutes=self.trading.config.schedule.signal_interval_minutes)
            while start <= end:
                slots["trading_cycle", start] = start
                start += step
            ingest = self.schedule.at(day, self.trading.config.schedule.daily_ingestion_time)
            slots["ingestion", ingest] = ingest
            slots["market_analysis", ingest] = max(ingest, self.calendar.session(day).close)
            report = self.schedule.at(day, self.trading.config.schedule.daily_report_time)
            slots["daily_report", report] = report
            if self.trading.config.ai.weekly_maintenance_enabled:
                weekly_slot = self.schedule.maintenance_slot(day)
                if self.schedule.ready_at("model_maintenance", weekly_slot) is not None:
                    slots["model_maintenance", weekly_slot] = self.schedule.maintenance_ready(day)
        attempts: dict[tuple[str, datetime], list[WorkerRun]] = {}
        slots = {key: at for key, at in slots.items() if at >= not_before}
        for row in runs:
            key = row.kind, row.slot
            slots.setdefault(key, row.slot)
            attempts.setdefault(key, []).append(row)
        result = []
        for key, at in sorted(slots.items(), key=lambda item: (item[1], item[0][0])):
            history = attempts.get(key, [])
            latest = history[-1] if history else None
            result.append(
                {
                    "kind": key[0],
                    "scheduled_at": at,
                    "status": latest.status if latest else "upcoming" if at >= now else "missed",
                    "attempts": len(history),
                    "failed_attempts": sum(row.status == "failed" for row in history),
                    "error": latest.error if latest else None,
                }
            )
        return result

    def _activity(self, s, run: PaperRun, start: datetime, now: datetime) -> list[dict[str, Any]]:
        filled = list(
            s.scalars(
                select(Order)
                .where(
                    Order.mode == "paper",
                    Order.broker == run.broker,
                    Order.paper_run_id == run.id,
                    Order.filled_qty > 0,
                    Order.filled_at >= start,
                    Order.filled_at <= now,
                )
                .order_by(Order.filled_at.desc(), Order.id.desc())
                .limit(30)
            )
        )
        decisions = {
            row.id: row
            for row in s.scalars(
                select(RiskDecisionRecord).where(
                    RiskDecisionRecord.id.in_([order.decision_id for order in filled])
                )
            )
        }
        candidates = {
            row.id: row
            for row in s.scalars(
                select(ScannerCandidate).where(
                    ScannerCandidate.id.in_([order.scanner_candidate_id for order in filled])
                )
            )
        }
        trades = list(
            s.scalars(
                select(Trade).where(
                    Trade.paper_run_id == run.id,
                    or_(
                        Trade.entry_order_id.in_([order.parent_id or order.id for order in filled]),
                        Trade.id.in_([order.trade_id for order in filled]),
                    ),
                )
            )
        )
        by_entry = {row.entry_order_id: row for row in trades}
        by_id = {row.id: row for row in trades}
        out = []
        for order in filled:
            decision = decisions.get(order.decision_id)
            candidate = candidates.get(order.scanner_candidate_id)
            trade = by_id.get(order.trade_id) or by_entry.get(order.parent_id or order.id)
            verb = "Bought" if order.side == "buy" else "Sold"
            price = (
                f"${order.filled_avg_price:,.2f}" if order.filled_avg_price else "an unknown price"
            )
            reason = (
                f"{(order.strategy or 'recorded').replace('_', ' ')} signal"
                if order.intent == "open"
                else (trade.exit_reason if trade and trade.exit_reason else order.leg).replace(
                    "_", " "
                )
            )
            if candidate is not None:
                reason += f", scanner rank #{candidate.rank}, score {candidate.score:.1f}"
            if decision is not None:
                verdict = "approved" if decision.approved else "refused"
                reason += f", risk decision #{decision.id} {verdict}"
            text = f"{verb} {order.filled_qty} {order.symbol} at {price}: {reason}."
            if order.intent == "open" and decision is not None and decision.stop is not None:
                risk = abs(decision.reference_price - decision.stop) * order.filled_qty
                text += (
                    f" Planned stop ${decision.stop:,.2f}; "
                    f"risk to stop ${risk:,.2f} before gaps/costs."
                )
                if decision.target is not None:
                    text += f" Target ${decision.target:,.2f}."
            out.append(
                {"id": f"order-{order.id}", "at": order.filled_at, "text": text, "kind": "fill"}
            )
        for note in s.scalars(
            select(Notification)
            .where(
                Notification.mode == "paper",
                Notification.created_at >= start,
                Notification.created_at <= now,
                Notification.severity.in_(("warning", "critical")),
            )
            .order_by(Notification.created_at.desc(), Notification.id.desc())
            .limit(15)
        ):
            out.append(
                {
                    "id": f"alert-{note.id}",
                    "at": note.created_at,
                    "text": f"{note.title}: {note.body}",
                    "kind": note.severity,
                }
            )
        return sorted(out, key=lambda row: (row["at"], row["id"]), reverse=True)[:30]
