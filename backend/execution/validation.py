"""Paper-trading validation: is the paper record long, large and clean enough to
*consider* live trading? It never authorizes anything.

Result categories are kept apart and never combined:

* ``paper``      round trips in the broker's paper account (the only category
                 the verdict uses);
* ``simulated``  round trips against the in-process simulated broker (tests,
                 demos);
* ``live``       round trips in a live account, if one was ever authorized;
* ``backtest``   stored backtests (counted, never mixed into P&L figures).

Criteria (``paper_trading.validation``):

1. at least ``min_calendar_days`` between the first and the latest paper
   account snapshot;
2. ``target_closed_trades`` closed round trips (below
   ``min_closed_trades_for_verdict`` there is no expectancy verdict: extend);
3. mean P&L per trade after *modeled* costs above
   ``min_expectancy_after_costs``. Modeled costs = commission on both legs plus
   half-spread and slippage on both legs (``backtest.costs``), charged on top of
   the paper fills, which do not model real execution;
4. peak-to-trough drawdown of paper equity within ``max_drawdown_pct``;
5. no unresolved critical discrepancy in the latest reconciliation (execution
   or risk-management failure: position mismatches, positions without a stop,
   refused snapshots ...);
6. reconciliation success rate at least ``min_reconciliation_success_rate``;
7. complete audit records: every filled entry/exit order has a risk decision,
   a strategy and a signal reference, every closed trade an entry order;
8. stable operation: worker job failure rate within ``max_job_failure_rate``.

Verdict: ``insufficient_data`` (keep testing), ``failing`` (a criterion with
enough data failed) or ``criteria_met``. ``criteria_met`` is not evidence of
future profitability and does not enable live trading.
"""

from __future__ import annotations

import math
import statistics
from collections import Counter
from typing import Any

from sqlalchemy import func, or_, select

from backend.backtesting.costs import modeled_round_trip_cost
from backend.core.clock import Clock
from backend.core.config import LoadedTradingConfig
from backend.core.provenance import json_safe
from backend.database.models import (
    AccountSnapshot,
    Backtest,
    Order,
    Reconciliation,
    Trade,
    WorkerRun,
)
from backend.database.repositories.paper_runs import current_run_clause
from backend.database.session import Database

DISCLAIMER = (
    "Paper-trading results use simulated fills in a paper account. Meeting these criteria "
    "does not guarantee or predict live profitability, and it does not enable live "
    "trading: an administrator must authorize live trading explicitly."
)
SIMULATED_BROKERS = {"simulated"}


def _drawdown(values: list[float]) -> float | None:
    if not values:
        return None
    peak, worst = -math.inf, 0.0
    for v in values:
        peak = max(peak, v)
        if peak > 0:
            worst = max(worst, (peak - v) / peak)
    return worst


class PaperValidation:
    def __init__(self, db: Database, trading: LoadedTradingConfig, clock: Clock):
        self.db = db
        self.trading = trading
        self.cfg = trading.config.paper_trading.validation
        self.costs = trading.config.backtest.costs
        self.clock = clock

    def _modeled_cost(self, t: Trade) -> float:
        return modeled_round_trip_cost(
            self.costs, t.qty, t.entry_price, t.exit_price or t.entry_price
        )

    def _trade_stats(self, trades: list[Trade]) -> dict[str, Any]:
        gross = [t.realized_pnl for t in trades if t.realized_pnl is not None]
        net = [t.realized_pnl - self._modeled_cost(t) for t in trades if t.realized_pnl is not None]
        wins = [x for x in net if x > 0]
        losses = [x for x in net if x < 0]
        by_strategy: dict[str, dict[str, Any]] = {}
        for t in trades:
            if t.realized_pnl is None:
                continue
            row = by_strategy.setdefault(
                t.strategy or "manual", {"trades": 0, "net_pnl": 0.0, "wins": 0}
            )
            n = t.realized_pnl - self._modeled_cost(t)
            row["trades"] += 1
            row["net_pnl"] += n
            row["wins"] += n > 0
        return {
            "closed_trades": len(trades),
            "gross_pnl": sum(gross),
            "modeled_costs": sum(gross) - sum(net) if net else 0.0,
            "net_pnl": sum(net),
            "expectancy_after_costs": statistics.fmean(net) if net else None,
            "expectancy_stdev": statistics.stdev(net) if len(net) > 1 else None,
            "win_rate": len(wins) / len(net) if net else None,
            "avg_win": statistics.fmean(wins) if wins else None,
            "avg_loss": statistics.fmean(losses) if losses else None,
            "profit_factor": (sum(wins) / -sum(losses)) if losses and wins else None,
            "exit_reasons": dict(Counter(t.exit_reason or "unknown" for t in trades)),
            "by_strategy": by_strategy,
        }

    def evaluate(self) -> dict[str, Any]:
        cfg = self.cfg
        now = self.clock.now()
        with self.db.session() as s:
            trades = list(
                s.scalars(
                    select(Trade)
                    .join(Order, Order.id == Trade.entry_order_id)
                    .where(Trade.status == "closed", Trade.exit_price.is_not(None))
                    .where(
                        or_(
                            Trade.mode == "live",
                            current_run_clause(Trade.paper_run_id, Order.broker),
                        )
                    )
                    .order_by(Trade.closed_at)
                )
            )
            brokers = dict(
                s.execute(
                    select(Order.id, Order.broker).where(
                        Order.id.in_([t.entry_order_id for t in trades])
                    )
                ).all()
            )
            categories: dict[str, list[Trade]] = {"paper": [], "simulated": [], "live": []}
            for t in trades:
                if t.mode == "live":
                    categories["live"].append(t)
                elif brokers.get(t.entry_order_id) in SIMULATED_BROKERS:
                    categories["simulated"].append(t)
                else:
                    categories["paper"].append(t)
            stats = {k: self._trade_stats(v) for k, v in categories.items()}
            backtests = s.scalar(select(func.count()).select_from(Backtest)) or 0

            source_broker = func.substr(AccountSnapshot.source, len("broker:") + 1)
            snaps = list(
                s.scalars(
                    select(AccountSnapshot)
                    .where(
                        AccountSnapshot.mode == "paper",
                        AccountSnapshot.source.like("broker:%"),
                        source_broker.not_in(SIMULATED_BROKERS),
                        current_run_clause(AccountSnapshot.paper_run_id, source_broker),
                    )
                    .order_by(AccountSnapshot.ts, AccountSnapshot.id)
                )
            )
            first, last = (snaps[0].ts, snaps[-1].ts) if snaps else (None, None)
            days = (last - first).days if snaps else 0
            drawdown = _drawdown([x.equity for x in snaps])

            recs = list(
                s.scalars(
                    select(Reconciliation)
                    .where(
                        Reconciliation.mode == "paper",
                        Reconciliation.broker.not_in(SIMULATED_BROKERS),
                        current_run_clause(Reconciliation.paper_run_id, Reconciliation.broker),
                    )
                    .order_by(Reconciliation.id)
                )
            )
            ok_recs = [r for r in recs if r.status != "failed"]
            rec_rate = len(ok_recs) / len(recs) if recs else None
            latest = ok_recs[-1] if ok_recs else None
            unresolved = [
                d for d in (latest.discrepancies if latest else []) if d["severity"] == "critical"
            ]

            filled = list(
                s.scalars(
                    select(Order).where(
                        Order.mode == "paper",
                        Order.broker.not_in(SIMULATED_BROKERS),
                        Order.leg.in_(("entry", "exit")),
                        Order.filled_qty > 0,
                        current_run_clause(Order.paper_run_id, Order.broker),
                    )
                )
            )
            incomplete = [
                o.id for o in filled if o.decision_id is None or not o.strategy or not o.signal_ref
            ]

            runs = list(
                s.scalars(
                    select(WorkerRun).where(
                        WorkerRun.mode == "paper",
                        or_(WorkerRun.broker.is_(None), WorkerRun.broker.not_in(SIMULATED_BROKERS)),
                        current_run_clause(
                            WorkerRun.paper_run_id, func.coalesce(WorkerRun.broker, "alpaca")
                        ),
                    )
                )
            )
            failed_runs = sum(1 for r in runs if r.status == "failed")
            job_rate = failed_runs / len(runs) if runs else None

        paper = stats["paper"]
        n = paper["closed_trades"]
        criteria: list[dict[str, Any]] = []

        def add(name: str, status: str, observed: Any, required: Any, note: str = "") -> None:
            criteria.append(
                {
                    "name": name,
                    "status": status,
                    "observed": observed,
                    "required": required,
                    "note": note,
                }
            )

        add(
            "calendar_days",
            "met" if days >= cfg.min_calendar_days else "insufficient_data",
            days,
            cfg.min_calendar_days,
        )
        if n >= cfg.target_closed_trades:
            add("closed_trades", "met", n, cfg.target_closed_trades)
        else:
            add(
                "closed_trades",
                "insufficient_data",
                n,
                cfg.target_closed_trades,
                "extend testing; trades are never forced to reach the target",
            )
        exp = paper["expectancy_after_costs"]
        if n < cfg.min_closed_trades_for_verdict or exp is None:
            add(
                "expectancy_after_costs",
                "insufficient_data",
                exp,
                f"> {cfg.min_expectancy_after_costs}",
                f"no verdict below {cfg.min_closed_trades_for_verdict} closed trades",
            )
        else:
            add(
                "expectancy_after_costs",
                "met" if exp > cfg.min_expectancy_after_costs else "failed",
                exp,
                f"> {cfg.min_expectancy_after_costs}",
            )
        if drawdown is None:
            add("max_drawdown", "insufficient_data", None, cfg.max_drawdown_pct)
        else:
            add(
                "max_drawdown",
                "met" if drawdown <= cfg.max_drawdown_pct else "failed",
                drawdown,
                cfg.max_drawdown_pct,
            )
        if latest is None:
            add("no_unresolved_critical_issues", "insufficient_data", None, 0)
        else:
            add(
                "no_unresolved_critical_issues",
                "met" if not unresolved else "failed",
                [f"{d['kind']}:{d.get('symbol') or '-'}" for d in unresolved],
                "none in the latest reconciliation",
            )
        if rec_rate is None:
            add(
                "reconciliation_success",
                "insufficient_data",
                None,
                cfg.min_reconciliation_success_rate,
            )
        else:
            add(
                "reconciliation_success",
                "met" if rec_rate >= cfg.min_reconciliation_success_rate else "failed",
                rec_rate,
                cfg.min_reconciliation_success_rate,
            )
        add(
            "complete_audit_records",
            "met"
            if filled and not incomplete
            else ("insufficient_data" if not filled else "failed"),
            {"filled_orders": len(filled), "incomplete_order_ids": incomplete[:50]},
            "every filled entry/exit has a risk decision, strategy and signal reference",
        )
        if job_rate is None:
            add("stable_operation", "insufficient_data", None, cfg.max_job_failure_rate)
        else:
            add(
                "stable_operation",
                "met" if job_rate <= cfg.max_job_failure_rate else "failed",
                job_rate,
                cfg.max_job_failure_rate,
            )

        statuses = {c["status"] for c in criteria}
        verdict = (
            "failing"
            if "failed" in statuses
            else "insufficient_data"
            if "insufficient_data" in statuses
            else "criteria_met"
        )
        return json_safe(
            {
                "evaluated_at": now,
                "verdict": verdict,
                "criteria": criteria,
                "results": {
                    "paper": {
                        **paper,
                        "first_snapshot": first,
                        "latest_snapshot": last,
                        "calendar_days": days,
                        "max_drawdown_pct": drawdown,
                        "latest_equity": snaps[-1].equity if snaps else None,
                    },
                    "simulated": stats["simulated"],
                    "live": stats["live"],
                    "backtest": {
                        "stored_backtests": backtests,
                        "note": "backtests are reported in their own records and never "
                        "combined with paper, simulated or live results",
                    },
                },
                "config_sha256": self.trading.sha256,
                "disclaimer": DISCLAIMER,
            }
        )


def report_markdown(result: dict[str, Any]) -> str:
    """A plain report of one evaluation (categories in separate sections)."""
    lines = [
        "# Paper-trading validation report",
        "",
        f"Evaluated: {result['evaluated_at']}  ",
        f"Verdict: **{result['verdict']}**  ",
        f"Config: `{result['config_sha256'][:12]}`",
        "",
        "| Criterion | Status | Observed | Required |",
        "|---|---|---|---|",
    ]
    for c in result["criteria"]:
        lines.append(f"| {c['name']} | {c['status']} | {c['observed']} | {c['required']} |")
    for cat in ("paper", "simulated", "live"):
        r = result["results"][cat]
        lines += [
            "",
            f"## {cat.capitalize()} results",
            "",
            f"- Closed trades: {r['closed_trades']}",
            f"- Net P&L after modeled costs: {r['net_pnl']}",
            f"- Expectancy after costs: {r['expectancy_after_costs']}",
            f"- Win rate: {r['win_rate']}",
        ]
    lines += [
        "",
        "## Backtest results",
        "",
        f"{result['results']['backtest']['stored_backtests']} stored backtests; see the backtest "
        "reports. Not combined with the categories above.",
        "",
        f"_{result['disclaimer']}_",
    ]
    return "\n".join(lines) + "\n"
