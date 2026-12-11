"""Stored paper-run decision chains and positions, with no execution authority."""

from __future__ import annotations

from contextlib import nullcontext
from datetime import date, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.core.calendar import TradingCalendar
from backend.core.clock import Clock
from backend.core.config import LoadedTradingConfig
from backend.core.enums import Timeframe
from backend.core.provenance import json_document
from backend.database.models import (
    ClaudeTraderCall,
    Instrument,
    Order,
    PaperRun,
    PriceBar,
    Reconciliation,
    RiskDecisionRecord,
    ScannerCandidate,
    SessionWatchlist,
    SignalRecord,
    Trade,
)
from backend.database.session import Database
from backend.execution.overview import recorded_protective_stop
from backend.execution.records import order_dict, trade_dict


def _run_document(run: PaperRun | None) -> dict[str, Any] | None:
    return (
        {
            "id": run.id,
            "broker": run.broker,
            "label": run.label,
            "started_at": run.started_at,
            "ended_at": run.ended_at,
            "simulated": run.broker == "simulated",
        }
        if run is not None
        else None
    )


class OperatorRecords:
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

    def _run(self, s, run_id: int | None = None) -> PaperRun | None:
        if self.mode != "paper" or self.broker is None:
            return None
        query = select(PaperRun).where(PaperRun.broker == self.broker)
        query = query.where(
            PaperRun.id == run_id if run_id is not None else PaperRun.ended_at.is_(None)
        )
        run = s.scalar(query)
        if run_id is not None and run is None:
            raise ValueError("That paper run is not available for this broker.")
        return run

    def _query(self, run: PaperRun):
        return (
            select(Trade)
            .join(Order, Order.id == Trade.entry_order_id)
            .where(
                Trade.mode == "paper",
                Order.mode == "paper",
                Trade.paper_run_id == run.id,
                Order.paper_run_id == run.id,
                Order.broker == run.broker,
                Trade.entry_at <= self.clock.now(),
            )
        )

    def journal(
        self,
        *,
        symbol: str | None = None,
        strategy: str | None = None,
        status: str | None = None,
        start: date | None = None,
        end: date | None = None,
        run_id: int | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        if start is not None and end is not None and start > end:
            raise ValueError("The first entry date must not follow the last entry date.")
        if not 1 <= limit <= 200 or offset < 0:
            raise ValueError("Choose 1 to 200 rows and a non-negative page offset.")
        with self.db.session() as s:
            run = self._run(s, run_id)
            runs = (
                list(
                    s.scalars(
                        select(PaperRun)
                        .where(PaperRun.broker == self.broker)
                        .order_by(PaperRun.id.desc())
                        .limit(100)
                    )
                )
                if self.mode == "paper" and self.broker is not None
                else []
            )
            trades = []
            if run is not None:
                query = self._query(run)
                if symbol:
                    query = query.where(Trade.symbol == symbol.upper())
                if strategy:
                    query = query.where(Trade.strategy == strategy)
                if status:
                    query = query.where(Trade.status == status)
                if start is not None:
                    query = query.where(Trade.entry_at >= self.calendar.daily_bar_timestamp(start))
                if end is not None:
                    query = query.where(
                        Trade.entry_at < self.calendar.daily_bar_timestamp(end + timedelta(days=1))
                    )
                rows = list(
                    s.scalars(
                        query.order_by(Trade.entry_at.desc(), Trade.id.desc())
                        .limit(limit + 1)
                        .offset(offset)
                    )
                )
                trades = [trade_dict(row) for row in rows[:limit]]
            else:
                rows = []
            return json_document(
                {
                    "mode": self.mode,
                    "paper_run": _run_document(run),
                    "runs": [_run_document(item) for item in runs],
                    "trades": trades,
                    "has_more": len(rows) > limit,
                    "offset": offset,
                    "note": "One selected paper run only. Archived runs are never combined. "
                    "Fills and modeled costs are not evidence of future profitability.",
                }
            )

    def decision_chain(
        self,
        trade_id: int,
        run_id: int | None = None,
        *,
        session: Session | None = None,
    ) -> dict[str, Any] | None:
        with self.db.session() if session is None else nullcontext(session) as s:
            run = self._run(s, run_id)
            trade = (
                s.scalar(self._query(run).where(Trade.id == trade_id)) if run is not None else None
            )
            if trade is None:
                return None
            entry = s.get(Order, trade.entry_order_id)
            assert entry is not None and run is not None
            orders = list(
                s.scalars(
                    select(Order)
                    .where(
                        Order.mode == "paper",
                        Order.broker == run.broker,
                        Order.paper_run_id == run.id,
                        (Order.id == entry.id)
                        | (Order.parent_id == entry.id)
                        | (Order.trade_id == trade.id),
                        Order.created_at <= self.clock.now(),
                    )
                    .order_by(Order.id)
                )
            )
            decisions = list(
                s.scalars(
                    select(RiskDecisionRecord)
                    .where(
                        RiskDecisionRecord.id.in_([order.decision_id for order in orders]),
                        RiskDecisionRecord.mode == "paper",
                        RiskDecisionRecord.paper_run_id == run.id,
                        RiskDecisionRecord.evaluated_at <= self.clock.now(),
                    )
                    .order_by(RiskDecisionRecord.id)
                )
            )
            signal = s.get(SignalRecord, entry.signal_id) if entry.signal_id else None
            candidate = (
                s.get(ScannerCandidate, entry.scanner_candidate_id)
                if entry.scanner_candidate_id
                else None
            )
            watchlist = s.get(SessionWatchlist, entry.watchlist_id) if entry.watchlist_id else None
            claude = _claude_decision(s, signal, trade.symbol, self.clock.now())
            return json_document(
                {
                    "paper_run": _run_document(run),
                    "trade": {**trade_dict(trade), "trailing_stop": trade.trailing_stop},
                    "watchlist": {
                        "id": watchlist.id,
                        "session_date": watchlist.session_date,
                        "scanner_run_id": watchlist.scanner_run_id,
                    }
                    if watchlist
                    else None,
                    "scanner": {
                        "id": candidate.id,
                        "run_id": candidate.run_id,
                        "rank": candidate.rank,
                        "score": candidate.score,
                        "reason": candidate.reason,
                        "indicators": candidate.indicators,
                        "flags": candidate.flags,
                    }
                    if candidate
                    else None,
                    "signal": {
                        "id": signal.id,
                        "strategy": signal.strategy,
                        "action": signal.action,
                        "as_of": signal.as_of,
                        "bar_ts": signal.bar_ts,
                        "reason": signal.reason,
                        "indicators": signal.indicators,
                        "confidence": signal.confidence,
                        "confidence_kind": signal.confidence_kind,
                    }
                    if signal
                    else None,
                    # claude_trader only: Claude's stored decision behind the signal,
                    # shown next to the risk engine's verdicts below.
                    "claude_decision": claude,
                    "signal_reference": entry.signal_ref,
                    "risk_decisions": [
                        {
                            "id": row.id,
                            "intent": row.intent,
                            "approved": row.approved,
                            "approved_qty": row.approved_qty,
                            "reference_price": row.reference_price,
                            "stop": row.stop,
                            "target": row.target,
                            "checks": row.checks,
                            "failed": row.failed,
                            "portfolio": row.portfolio,
                            "market": row.market,
                            "controls": row.controls,
                            "config_sha256": row.config_sha256,
                            "actor": row.actor,
                            "decided_at": row.decided_at,
                        }
                        for row in decisions
                    ],
                    "orders": [
                        {
                            **order_dict(order),
                            "decision_id": order.decision_id,
                            "filled_at": order.filled_at,
                        }
                        for order in orders
                    ],
                }
            )

    def positions(self) -> dict[str, Any]:
        now = self.clock.now()
        with self.db.session() as s:
            run = self._run(s)
            rec = (
                s.scalar(
                    select(Reconciliation)
                    .where(
                        Reconciliation.mode == "paper",
                        Reconciliation.broker == run.broker,
                        Reconciliation.paper_run_id == run.id,
                        Reconciliation.status != "failed",
                        Reconciliation.finished_at <= now,
                    )
                    .order_by(Reconciliation.id.desc())
                    .limit(1)
                )
                if run
                else None
            )
            trades = list(s.scalars(self._query(run).where(Trade.status == "open"))) if run else []
            by_symbol: dict[str, list[Trade]] = {}
            for trade in trades:
                by_symbol.setdefault(trade.symbol, []).append(trade)
            items = []
            orders = (
                list(
                    s.scalars(
                        select(Order).where(
                            Order.mode == "paper",
                            Order.broker == run.broker,
                            Order.paper_run_id == run.id,
                            Order.leg == "stop_loss",
                        )
                    )
                )
                if run
                else []
            )
            for position in rec.positions if rec else []:
                qty = float(position["qty"])
                if not qty:
                    continue
                symbol = position["symbol"]
                matches = by_symbol.get(symbol, [])
                trade = matches[0] if len(matches) == 1 else None
                stop = recorded_protective_stop(position, orders)
                mark = position.get("market_price")
                price = float(mark) if mark is not None else None
                entry_price = float(position["avg_entry_price"])
                risk_per_share = (
                    abs(trade.entry_price - trade.stop_price)
                    if trade is not None and trade.stop_price is not None
                    else None
                )
                levels = [
                    ("Protective stop", stop, -1),
                    ("Target", trade.target_price if trade else None, 1),
                    ("Daily trailing-stop rule", trade.trailing_stop if trade else None, -1),
                ]
                distances = [
                    {
                        "rule": name,
                        "level": level,
                        "distance_pct": max(
                            0.0, (level - price) * direction * (1 if qty > 0 else -1) / price
                        ),
                    }
                    for name, level, direction in levels
                    if level is not None and price is not None and price > 0
                ]
                bars = list(
                    s.scalars(
                        select(PriceBar)
                        .join(Instrument)
                        .where(
                            Instrument.symbol == symbol,
                            PriceBar.timeframe == Timeframe.DAY_1.value,
                            PriceBar.adjustment == self.trading.config.data.bar_adjustment.value,
                            PriceBar.available_at <= now,
                            PriceBar.ts <= now,
                        )
                        .order_by(PriceBar.ts.desc())
                        .limit(60)
                    )
                )
                items.append(
                    {
                        "symbol": symbol,
                        "qty": qty,
                        "entry_price": entry_price,
                        "market_price": price,
                        "trade_id": trade.id if trade else None,
                        "stop": stop,
                        "initial_stop": trade.stop_price if trade else None,
                        "target": trade.target_price if trade else None,
                        "trailing_stop": trade.trailing_stop if trade else None,
                        "r_multiple": (price - entry_price)
                        * (1 if qty > 0 else -1)
                        / risk_per_share
                        if risk_per_share and price is not None
                        else None,
                        "days_held": (
                            self.calendar.local_date(now) - self.calendar.local_date(trade.entry_at)
                        ).days
                        if trade
                        else None,
                        "closest_price_rule": min(distances, key=lambda item: item["distance_pct"])
                        if distances
                        else None,
                        "protection_verified": stop is not None
                        and rec.status == "ok"
                        and not any(
                            problem.get("symbol") == symbol
                            and problem.get("severity") == "critical"
                            for problem in rec.discrepancies
                        )
                        if trade and rec
                        else False,
                        "bars": [{"ts": bar.ts, "close": bar.close} for bar in reversed(bars)],
                    }
                )
            return json_document(
                {
                    "mode": self.mode,
                    "paper_run": _run_document(run),
                    "as_of": rec.finished_at if rec else None,
                    "positions": items,
                    "note": "Stored broker positions, not a live quote. Stop/target levels are "
                    "recorded plans; confirm broker protection after any discrepancy. "
                    "Trailing stops are daily-close rules, not replacement broker orders. "
                    "Closest price level is distance only; regime, earnings, trend or time "
                    "rules can exit earlier. Missing or ambiguous journal matches stay unknown.",
                }
            )


def _claude_decision(
    s: Session, signal: SignalRecord | None, symbol: str, now: Any
) -> dict[str, Any] | None:
    """The claude_trader decision a signal came from (linked by ``claude_call_id``)."""
    if signal is None or signal.strategy != "claude_trader":
        return None
    call_id = (signal.indicators or {}).get("claude_call_id")
    if not isinstance(call_id, int | float):
        return None
    call = s.get(ClaudeTraderCall, int(call_id))
    if call is None or call.created_at > now:
        return None
    decision = next((d for d in call.decisions or [] if d.get("symbol") == symbol), None)
    return {
        "call_id": call.id,
        "for_session": call.for_session,
        "decided_at": call.created_at,
        "model_used": call.model_used,
        "market_view": call.reason,
        "decision": decision,
        "cost_usd": call.cost_usd,
    }
