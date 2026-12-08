"""Paper-ledger evidence and disable-only entry controls; no broker/risk access."""

from __future__ import annotations

from collections import defaultdict
from contextlib import nullcontext
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.backtesting.costs import modeled_round_trip_cost
from backend.core.clock import Clock
from backend.core.config import LoadedTradingConfig
from backend.core.errors import RiskControlStateError
from backend.core.events import EventKind, EventSink, Severity, safe_emit
from backend.core.logging import redact
from backend.database.models import AccountSnapshot, Order, PaperStrategyControl, Trade
from backend.database.repositories.paper_runs import active_run_id, current_run_clause
from backend.database.repositories.system import AuditRepository
from backend.database.repositories.upsert import bulk_upsert
from backend.database.session import Database


class PaperStrategyPerformance:
    def __init__(
        self,
        db: Database,
        trading: LoadedTradingConfig,
        clock: Clock,
        mode: str,
        *,
        broker: str | None = None,
        events: EventSink | None = None,
    ):
        self.db, self.config, self.clock, self.mode = db, trading.config, clock, mode
        self.broker, self.events = broker, events

    def require_paper(self) -> None:
        if self.mode != "paper":
            raise RiskControlStateError("Automatic strategy controls are paper-only.")

    def _trades(
        self, s: Session, *, strategy: str | None = None, since: datetime | None = None
    ) -> list[tuple[Trade, str]]:
        q = (
            select(Trade, Order.broker)
            .join(Order, Order.id == Trade.entry_order_id)
            .where(
                Trade.mode == "paper",
                Order.mode == "paper",
                Trade.status == "closed",
                Trade.closed_at <= self.clock.now(),
                current_run_clause(Trade.paper_run_id, Order.broker),
            )
            .order_by(Trade.closed_at, Trade.id)
        )
        if self.broker is not None:
            q = q.where(Order.broker == self.broker)
        if strategy is not None:
            q = q.where(Trade.strategy == strategy)
        if since is not None:
            q = q.where(Trade.closed_at > since)
        return [(trade, broker) for trade, broker in s.execute(q)]

    def _stats(self, s: Session, broker: str, trades: list[Trade]) -> dict[str, Any]:
        priced = [t for t in trades if t.realized_pnl is not None and t.exit_price is not None]
        gross = [t.realized_pnl for t in priced]
        costs = [
            modeled_round_trip_cost(self.config.backtest.costs, t.qty, t.entry_price, t.exit_price)
            for t in priced
        ]
        net = [pnl - cost for pnl, cost in zip(gross, costs, strict=True)]
        gains, losses = sum(max(v, 0) for v in net), -sum(min(v, 0) for v in net)
        baseline = (
            s.scalar(
                select(AccountSnapshot.equity)
                .where(
                    AccountSnapshot.mode == "paper",
                    AccountSnapshot.source == f"broker:{broker}",
                    current_run_clause(AccountSnapshot.paper_run_id, broker),
                    AccountSnapshot.ts <= min(t.entry_at for t in priced),
                )
                .order_by(AccountSnapshot.ts.desc(), AccountSnapshot.id.desc())
                .limit(1)
            )
            if priced
            else None
        )
        cumulative = peak = amount = pct = 0.0
        for value in net:
            cumulative += value
            peak = max(peak, cumulative)
            amount = max(amount, peak - cumulative)
            if baseline is not None and baseline > 0:
                pct = max(pct, (peak - cumulative) / (baseline + peak))
        return {
            "broker": broker,
            "paper_run_id": active_run_id(s, "paper", broker) or 0,
            "category": "simulated" if broker == "simulated" else "paper",
            "trade_count": len(priced),
            "total_closed_trades": len(trades),
            "unpriced_closed_trades": len(trades) - len(priced),
            "gross_pnl": sum(gross),
            "modeled_costs": sum(costs),
            "net_pnl": sum(net),
            "expectancy_after_costs": sum(net) / len(net) if net else None,
            "win_rate": sum(v > 0 for v in net) / len(net) if net else None,
            "profit_factor": gains / losses if losses else None,
            "profit_factor_note": "No priced losing trades yet." if not losses else None,
            "baseline_equity": baseline,
            "max_drawdown_amount": amount if net else None,
            "max_drawdown_pct": pct if net and baseline is not None and baseline > 0 else None,
        }

    def status(self) -> dict[str, Any]:
        with self.db.session() as s:
            controls = {c.strategy: c for c in s.scalars(select(PaperStrategyControl))}
            groups: dict[tuple[str, str], list[Trade]] = defaultdict(list)
            for trade, broker in self._trades(s):
                groups[(trade.strategy or "manual", broker)].append(trade)
            performance: dict[str, list[dict[str, Any]]] = defaultdict(list)
            for (strategy, broker), trades in sorted(groups.items()):
                performance[strategy].append(self._stats(s, broker, trades))
            names = sorted(set(self.config.strategies) | set(controls) | set(performance))
            strategies = []
            for name in names:
                control = controls.get(name)
                configured = self.config.strategies.get(name)
                strategies.append(
                    {
                        "strategy": name,
                        "configured_enabled": bool(configured and configured.enabled),
                        "enabled": bool(configured and configured.enabled)
                        and not (control and control.disabled),
                        "benched": bool(control and control.disabled),
                        "reason": control.reason if control else None,
                        "updated_at": control.updated_at if control else None,
                        "updated_by": control.updated_by if control else None,
                        "review_since": control.review_since if control else None,
                        "bench_metrics": control.metrics if control else None,
                        "performance": performance[name],
                    }
                )
        cfg = self.config.autopilot
        return {
            "mode": self.mode,
            "results_mode": "paper",
            "auto_disable_strategy": cfg.auto_disable_strategy,
            "min_closed_trades": cfg.strategy_min_closed_trades,
            "max_drawdown_pct": min(
                cfg.strategy_max_drawdown_pct, self.config.risk.max_drawdown_pct
            ),
            "strategies": strategies,
            "note": (
                "Closed paper-ledger results, separated by broker; simulated results are not "
                "paper-validation evidence. Costs are conservative modeled commission, spread "
                "and slippage, not verified fees; additional market impact is unknown. "
                "Drawdown uses realized after-cost strategy P&L relative to account equity "
                "before its first measured entry (null without that snapshot), not intratrade "
                "mark-to-market. No strategy passed walk-forward. Small samples are not proof "
                "of profitability. Human resume starts a new auto-bench sample."
            ),
        }

    def entry_block_reason(self, strategy: str) -> str | None:
        self.require_paper()
        configured = self.config.strategies.get(strategy)
        if configured is not None and not configured.enabled:
            return f"Strategy {strategy} is disabled in the current configuration."
        with self.db.session() as s:
            row = s.get(PaperStrategyControl, strategy)
            return (
                f"Strategy {strategy} is auto-benched: {row.reason}"
                if row and row.disabled
                else None
            )

    def review(self) -> list[dict[str, Any]]:
        self.require_paper()
        cfg = self.config.autopilot
        if not cfg.auto_disable_strategy:
            return []
        if self.broker is None:
            raise RiskControlStateError("Select a paper broker before reviewing strategies.")
        decisions = []
        for name, configured in self.config.strategies.items():
            if not configured.enabled:
                continue
            with self.db.session() as s:
                bulk_upsert(
                    s,
                    PaperStrategyControl.__table__,
                    [
                        {
                            "strategy": name,
                            "disabled": False,
                            "reason": "Paper strategy control initialized; config still applies.",
                            "updated_by": "system",
                            "updated_at": self.clock.now(),
                            "metrics": {},
                            "review_since": None,
                        }
                    ],
                    ["strategy"],
                )
                row = s.scalar(
                    select(PaperStrategyControl)
                    .where(PaperStrategyControl.strategy == name)
                    .with_for_update()
                )
                assert row is not None
                if row.disabled:
                    continue
                trades = [t for t, _ in self._trades(s, strategy=name, since=row.review_since)]
                stats = self._stats(s, self.broker, trades)
                reason = "Not enough priced closed trades for automatic review."
                disable = False
                if stats["trade_count"] >= cfg.strategy_min_closed_trades:
                    dd = stats["max_drawdown_pct"]
                    limit = min(cfg.strategy_max_drawdown_pct, self.config.risk.max_drawdown_pct)
                    triggers = []
                    if stats["expectancy_after_costs"] < 0:
                        triggers.append(
                            f"modeled after-cost expectancy is "
                            f"${stats['expectancy_after_costs']:+.2f} per trade"
                        )
                    if dd is not None and dd >= limit:
                        triggers.append(
                            f"realized strategy drawdown is {dd:.2%} (limit {limit:.2%})"
                        )
                    disable = bool(triggers)
                    reason = (
                        f"After {stats['trade_count']} priced closed trades, "
                        + "; ".join(triggers)
                        + "."
                        if disable
                        else "The current sample does not trigger auto-bench."
                    )
                decision = {"strategy": name, "disabled": disable, "reason": reason, **stats}
                decisions.append(decision)
                if disable:
                    row.disabled, row.reason = True, reason
                    row.updated_at, row.updated_by = self.clock.now(), "system"
                    row.metrics = stats
                AuditRepository(s).record(
                    "system",
                    "autopilot.strategy_benched" if disable else "autopilot.strategy_reviewed",
                    self.clock.now(),
                    "paper_strategy",
                    name,
                    decision,
                )
            if disable:
                safe_emit(
                    self.events,
                    EventKind.AUTOPILOT,
                    f"Paper strategy auto-benched: {name}",
                    f"{reason} New entries are disabled; existing exits and protective stops "
                    "continue. A trader must explicitly re-enable it after review.",
                    severity=Severity.WARNING,
                    details=decision,
                )
        return decisions

    def resume(
        self, strategy: str, actor: str, reason: str, *, session: Session | None = None
    ) -> None:
        self.require_paper()
        reason = redact(reason.strip())
        if actor == "system" or not 3 <= len(reason) <= 500:
            raise ValueError("A human trader and a reason of 3-500 characters are required.")
        with self.db.session() if session is None else nullcontext(session) as s:
            row = s.scalar(
                select(PaperStrategyControl)
                .where(PaperStrategyControl.strategy == strategy)
                .with_for_update()
            )
            if row is None or not row.disabled:
                raise RiskControlStateError("This strategy is not auto-benched.")
            row.disabled = False
            row.reason, row.updated_by, row.updated_at = reason, actor, self.clock.now()
            row.review_since = self.clock.now()
            AuditRepository(s).record(
                actor,
                "autopilot.strategy_resumed",
                self.clock.now(),
                "paper_strategy",
                strategy,
                {"reason": reason, "new_sample": True},
            )
