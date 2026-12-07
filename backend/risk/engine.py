"""The risk engine: one pure function from (proposal, portfolio, market, controls)
to a ``RiskDecision``.

Every order, from any source, must be approved here before it can reach a
broker (see ``backend/risk/approval.py`` and ``backend/execution/gateway.py``).
The engine:

* imports nothing from strategies, AI, backtesting, execution, brokerages, the
  API, the database or the data layer (architecture tests enforce this);
* reads limits only from ``RiskConfig``, which is immutable, and never changes
  them;
* does no I/O and keeps no state, so the same inputs always give the same
  decision;
* records every check it ran, with the values it compared, whether it passed or
  not.

Orders that open a position must pass every check. Reduce-only orders (closing
an existing position) are exempt from the trading halt, the loss limits and the
order-count limit, because blocking them could only increase risk; the kill
switch, market hours, data validity and duplicate checks still apply to them.
"""

from __future__ import annotations

import math
from collections.abc import Iterable

import numpy as np

from backend.core.config import RiskConfig
from backend.risk.models import (
    CheckResult,
    ControlState,
    HaltReason,
    MarketState,
    OrderIntent,
    OrderProposal,
    OrderSide,
    PortfolioState,
    RiskDecision,
    SymbolMarket,
)

# Tolerance for floating-point comparisons at a limit: a value equal to the
# limit counts as reaching it, and an exact share count is not lost to rounding.
EPS = 1e-9

CHECK_ORDER = (
    "kill_switch",
    "order_valid",
    "portfolio_state",
    "trading_halt",
    "daily_loss",
    "drawdown",
    "market_hours",
    "data_freshness",
    "duplicate_order",
    "order_rate",
    # opening orders
    "stop_loss",
    "short_selling",
    "market_regime",
    "liquidity",
    "open_positions",
    "risk_per_trade",
    "portfolio_risk",
    "position_size",
    "gross_exposure",
    "sector_exposure",
    "correlated_exposure",
    "participation",
    "buying_power",
    # reduce-only orders
    "close_position",
)


def reached(value: float, limit: float) -> bool:
    """True when ``value`` is at or beyond ``limit``."""
    return value >= limit - EPS


def floor_qty(value: float) -> int:
    if not math.isfinite(value) or value <= 0:
        return 0
    return max(0, math.floor(value + EPS))


def _finite_positive(x: float | None) -> bool:
    return x is not None and math.isfinite(x) and x > 0


def correlation(a: np.ndarray | None, b: np.ndarray | None, min_obs: int) -> float | None:
    """Pearson correlation over observations present in both, or None when there
    are fewer than ``min_obs`` of them or either side does not vary."""
    if a is None or b is None or len(a) != len(b):
        return None
    mask = np.isfinite(a) & np.isfinite(b)
    if int(mask.sum()) < min_obs:
        return None
    x, y = a[mask], b[mask]
    sx, sy = float(np.std(x)), float(np.std(y))
    if sx == 0 or sy == 0:
        return None
    return float(np.mean((x - x.mean()) * (y - y.mean())) / (sx * sy))


class RiskEngine:
    def __init__(self, config: RiskConfig, config_sha256: str = ""):
        self.config = config
        self.config_sha256 = config_sha256

    @property
    def min_correlation_obs(self) -> int:
        return max(10, self.config.correlation_lookback_days // 2)

    # -- public ----------------------------------------------------------------------

    def evaluate(
        self,
        proposal: OrderProposal,
        portfolio: PortfolioState,
        market: MarketState,
        controls: ControlState,
    ) -> RiskDecision:
        p = proposal
        opening = p.intent is OrderIntent.OPEN
        sm = market.symbol(p.symbol)
        price = sm.price.price if sm.price is not None and sm.price.valid else None

        daily, daily_breach = self._daily_loss(portfolio, opening)
        drawdown, drawdown_breach = self._drawdown(portfolio, opening)
        portfolio_check = self._portfolio_state(portfolio, opening)
        checks: list[CheckResult] = [
            self._kill_switch(controls),
            self._order_valid(p),
            portfolio_check,
            self._trading_halt(controls, opening),
            daily,
            drawdown,
            self._market_hours(market),
            self._data_freshness(sm, market),
            self._duplicate(p, portfolio),
            self._order_rate(portfolio, opening),
        ]
        if opening:
            stop_check = self._stop_loss(p, price)
            checks += [
                stop_check,
                self._short_selling(p),
                self._market_regime(market),
                self._liquidity(sm),
                self._open_positions(p, portfolio),
            ]
            sizable = price is not None and stop_check.passed and portfolio_check.passed
            if sizable:
                checks += self._sizing(p, portfolio, market, sm, price)
        else:
            checks.append(self._close_position(p, portfolio))

        gates_ok = all(c.passed for c in checks)
        caps = [(c.max_qty, c.name) for c in checks if c.max_qty is not None]
        if p.requested_qty is not None:
            caps.append((p.requested_qty, "requested"))
        # An order is sized only by its own limits: a requested quantity alone is not enough.
        sized = any(c.max_qty is not None for c in checks)
        qty, binding = min(caps) if caps else (0, None)
        approved = gates_ok and sized and qty >= 1
        if not approved:
            failed = [c.name for c in checks if not c.passed]
            binding = failed[0] if failed else ("sizing_unavailable" if not sized else binding)
            qty = 0
        halt = (
            HaltReason.DRAWDOWN
            if drawdown_breach
            else (HaltReason.DAILY_LOSS if daily_breach else None)
        )
        return RiskDecision(
            proposal=p,
            approved=approved,
            approved_qty=int(qty),
            binding_limit=binding,
            checks=tuple(checks),
            halt=halt,
            config_sha256=self.config_sha256,
            market_price=price,
        )

    def loss_limits(self, portfolio: PortfolioState) -> HaltReason | None:
        """Whether the portfolio has reached the daily-loss or drawdown limit,
        independent of any order (used on every equity update)."""
        _, daily = self._daily_loss(portfolio, opening=True)
        _, dd = self._drawdown(portfolio, opening=True)
        if dd:
            return HaltReason.DRAWDOWN
        return HaltReason.DAILY_LOSS if daily else None

    # -- gate checks -------------------------------------------------------------------

    def _kill_switch(self, controls: ControlState) -> CheckResult:
        if controls.kill_switch:
            return CheckResult(
                "kill_switch",
                False,
                f"kill switch is active ({controls.kill_switch_reason or 'no reason given'}); "
                "no orders of any kind",
                {"active": True, "reason": controls.kill_switch_reason},
            )
        return CheckResult("kill_switch", True, "kill switch is off", {"active": False})

    def _order_valid(self, p: OrderProposal) -> CheckResult:
        problems = []
        if not p.symbol:
            problems.append("symbol is empty")
        if not p.idempotency_key:
            problems.append("idempotency key is empty")
        if not _finite_positive(p.reference_price):
            problems.append("reference price must be positive and finite")
        for name, value in (("stop", p.stop), ("target", p.target)):
            if value is not None and not _finite_positive(value):
                problems.append(f"{name} must be positive and finite")
        if p.requested_qty is not None and p.requested_qty < 1:
            problems.append("requested quantity must be at least 1")
        if (
            p.intent is OrderIntent.OPEN
            and p.target is not None
            and _finite_positive(p.target)
            and _finite_positive(p.reference_price)
        ):
            wrong = (
                p.target <= p.reference_price
                if p.side is OrderSide.BUY
                else p.target >= p.reference_price
            )
            if wrong:
                problems.append("target is on the wrong side of the reference price")
        observed = {
            "symbol": p.symbol,
            "side": p.side.value,
            "intent": p.intent.value,
            "reference_price": p.reference_price,
            "stop": p.stop,
            "target": p.target,
            "requested_qty": p.requested_qty,
        }
        if problems:
            return CheckResult(
                "order_valid", False, "invalid order: " + "; ".join(problems), observed
            )
        return CheckResult("order_valid", True, "order fields are valid", observed)

    def _portfolio_state(self, pf: PortfolioState, opening: bool) -> CheckResult:
        observed = {
            "equity": pf.equity,
            "cash": pf.cash,
            "buying_power": pf.buying_power,
            "start_of_day_equity": pf.start_of_day_equity,
            "peak_equity": pf.peak_equity,
        }
        problems = [
            name
            for name in ("equity", "start_of_day_equity", "peak_equity")
            if not _finite_positive(getattr(pf, name))
        ]
        if not (math.isfinite(pf.cash) and math.isfinite(pf.buying_power)):
            problems.append("cash and buying power must be finite")
        if not problems:
            return CheckResult("portfolio_state", True, "portfolio state is valid", observed)
        message = "portfolio state unusable: " + ", ".join(problems)
        if not opening:
            return CheckResult(
                "portfolio_state", True, message + " (exit allowed: reduces risk)", observed
            )
        return CheckResult("portfolio_state", False, message, observed)

    def _trading_halt(self, controls: ControlState, opening: bool) -> CheckResult:
        observed = {"halted": controls.halted, "reason": controls.halt_reason}
        if not controls.halted:
            return CheckResult("trading_halt", True, "trading is not halted", observed)
        if not opening:
            return CheckResult(
                "trading_halt",
                True,
                f"trading halted ({controls.halt_reason}); exit allowed: reduces risk",
                observed,
            )
        return CheckResult(
            "trading_halt",
            False,
            f"trading halted ({controls.halt_reason}) until an administrator resets it",
            observed,
        )

    def _loss_check(
        self, name: str, reference: float, equity: float, limit: float, opening: bool, label: str
    ) -> tuple[CheckResult, bool]:
        if not (_finite_positive(reference) and math.isfinite(equity)):
            check = CheckResult(
                name,
                not opening,
                f"{label} cannot be measured: reference equity unavailable",
                {"reference_equity": reference, "equity": equity},
                {"max_pct": limit},
            )
            return check, False
        loss = max(0.0, (reference - equity) / reference)
        breach = reached(loss, limit)
        observed = {"reference_equity": reference, "equity": equity, "loss_pct": loss}
        if not breach:
            return (
                CheckResult(
                    name,
                    True,
                    f"{label} {loss:.2%} below limit {limit:.2%}",
                    observed,
                    {"max_pct": limit},
                ),
                False,
            )
        message = f"{label} {loss:.2%} reached limit {limit:.2%}: trading halts"
        if not opening:
            message += "; exit allowed: reduces risk"
        return CheckResult(name, not opening, message, observed, {"max_pct": limit}), True

    def _daily_loss(self, pf: PortfolioState, opening: bool) -> tuple[CheckResult, bool]:
        return self._loss_check(
            "daily_loss",
            pf.start_of_day_equity,
            pf.equity,
            self.config.max_daily_loss_pct,
            opening,
            "daily loss",
        )

    def _drawdown(self, pf: PortfolioState, opening: bool) -> tuple[CheckResult, bool]:
        return self._loss_check(
            "drawdown", pf.peak_equity, pf.equity, self.config.max_drawdown_pct, opening, "drawdown"
        )

    def _market_hours(self, m: MarketState) -> CheckResult:
        observed = {
            "submit_at": m.submit_at.isoformat(),
            "window_start": m.window_start.isoformat() if m.window_start else None,
            "window_end": m.window_end.isoformat() if m.window_end else None,
        }
        if m.session_open is None or m.window_start is None or m.window_end is None:
            return CheckResult(
                "market_hours", False, "no trading session at the submission time", observed
            )
        if not (m.window_start <= m.submit_at <= m.window_end):
            return CheckResult(
                "market_hours", False, "submission time is outside the trading window", observed
            )
        return CheckResult("market_hours", True, "inside the trading window", observed)

    def _data_freshness(self, sm: SymbolMarket, m: MarketState) -> CheckResult:
        snap = sm.price
        if snap is None:
            return CheckResult("data_freshness", False, "no price available", {})
        observed = {
            "price": snap.price,
            "ts": snap.ts.isoformat(),
            "source": snap.source,
            "age_seconds": (m.submit_at - snap.ts).total_seconds(),
            "stale": snap.stale,
            "issues": list(sm.issues),
        }
        if not snap.valid:
            return CheckResult(
                "data_freshness", False, "price is not positive and finite", observed
            )
        if snap.stale:
            return CheckResult("data_freshness", False, f"stale price: {snap.reason}", observed)
        if sm.issues:
            return CheckResult(
                "data_freshness", False, f"data issues: {', '.join(sm.issues)}", observed
            )
        if snap.ts > m.submit_at:
            return CheckResult(
                "data_freshness", False, "price is timestamped after the submission time", observed
            )
        return CheckResult("data_freshness", True, f"fresh {snap.source} price", observed)

    def _duplicate(self, p: OrderProposal, pf: PortfolioState) -> CheckResult:
        pending_keys = {o.idempotency_key for o in pf.pending}
        observed = {"idempotency_key": p.idempotency_key}
        if p.idempotency_key in pf.used_keys or p.idempotency_key in pending_keys:
            return CheckResult(
                "duplicate_order", False, "idempotency key was already used", observed
            )
        same = [o for o in pf.pending if o.symbol == p.symbol]
        if same:
            return CheckResult(
                "duplicate_order",
                False,
                f"an order for {p.symbol} is already pending",
                {**observed, "pending": [o.idempotency_key for o in same]},
            )
        if p.intent is OrderIntent.OPEN and pf.holding(p.symbol) is not None:
            return CheckResult(
                "duplicate_order",
                False,
                f"a position in {p.symbol} is already open (adding to positions is not allowed)",
                {**observed, "held_qty": pf.holding(p.symbol).qty},
            )
        return CheckResult("duplicate_order", True, "no duplicate order or position", observed)

    def _order_rate(self, pf: PortfolioState, opening: bool) -> CheckResult:
        limit = self.config.max_orders_per_day
        observed = {"orders_today": pf.orders_today}
        if pf.orders_today < limit:
            return CheckResult(
                "order_rate",
                True,
                f"{pf.orders_today} orders today, limit {limit}",
                observed,
                {"max_orders_per_day": limit},
            )
        if not opening:
            return CheckResult(
                "order_rate",
                True,
                f"daily order limit {limit} reached; exit allowed: reduces risk",
                observed,
                {"max_orders_per_day": limit},
            )
        return CheckResult(
            "order_rate",
            False,
            f"daily order limit reached: {pf.orders_today} of {limit}",
            observed,
            {"max_orders_per_day": limit},
        )

    # -- opening orders ----------------------------------------------------------------

    def _stop_loss(self, p: OrderProposal, price: float | None) -> CheckResult:
        observed = {"stop": p.stop, "reference_price": p.reference_price, "market_price": price}
        limit = {"require_stop_loss": self.config.require_stop_loss}
        if p.stop is None:
            if self.config.require_stop_loss:
                return CheckResult("stop_loss", False, "a stop-loss is required", observed, limit)
            return CheckResult(
                "stop_loss",
                True,
                "no stop-loss (allowed by risk.require_stop_loss)",
                observed,
                limit,
            )
        if not _finite_positive(p.stop):
            return CheckResult(
                "stop_loss", False, "stop-loss is not a valid price", observed, limit
            )
        prices = [x for x in (p.reference_price, price) if _finite_positive(x)]
        if p.side is OrderSide.BUY:
            wrong = any(p.stop >= x for x in prices)
            side = "below"
        else:
            wrong = any(p.stop <= x for x in prices)
            side = "above"
        if wrong:
            return CheckResult(
                "stop_loss",
                False,
                f"stop-loss must be {side} the reference and market prices",
                observed,
                limit,
            )
        return CheckResult("stop_loss", True, f"stop-loss {side} entry", observed, limit)

    def _short_selling(self, p: OrderProposal) -> CheckResult:
        limit = {"allow_short": self.config.allow_short}
        if not p.opens_short:
            return CheckResult("short_selling", True, "long position", {"short": False}, limit)
        if self.config.allow_short:
            return CheckResult(
                "short_selling", True, "short selling allowed", {"short": True}, limit
            )
        return CheckResult(
            "short_selling",
            False,
            "short selling is disabled (risk.allow_short)",
            {"short": True},
            limit,
        )

    def _market_regime(self, m: MarketState) -> CheckResult:
        observed = {
            "regime": m.regime,
            "allows_entries": m.regime_allows_entries,
            "exposure_multiplier": m.regime_exposure_multiplier,
        }
        if m.regime_allows_entries:
            label = m.regime or "not evaluated"
            return CheckResult(
                "market_regime", True, f"regime {label} allows new entries", observed
            )
        return CheckResult(
            "market_regime",
            False,
            f"regime {m.regime or 'unknown'}: the configured policy allows no new entries",
            observed,
        )

    def _liquidity(self, sm: SymbolMarket) -> CheckResult:
        minimum = self.config.min_avg_dollar_volume
        observed = {
            "avg_dollar_volume": sm.avg_dollar_volume,
            "avg_daily_volume": sm.avg_daily_volume,
        }
        limit = {"min_avg_dollar_volume": minimum}
        if not (_finite_positive(sm.avg_dollar_volume) and _finite_positive(sm.avg_daily_volume)):
            return CheckResult("liquidity", False, "no volume history", observed, limit)
        if sm.avg_dollar_volume < minimum:
            return CheckResult(
                "liquidity",
                False,
                f"average dollar volume ${sm.avg_dollar_volume:,.0f} below ${minimum:,.0f}",
                observed,
                limit,
            )
        return CheckResult("liquidity", True, "liquid enough", observed, limit)

    def _open_positions(self, p: OrderProposal, pf: PortfolioState) -> CheckResult:
        held = {s for s, h in pf.holdings.items() if h.qty != 0}
        pending = {o.symbol for o in pf.pending if o.intent is OrderIntent.OPEN} - held
        count = len(held | pending)
        limit = self.config.max_open_positions
        observed = {"open_positions": len(held), "pending_entries": len(pending)}
        if count < limit:
            return CheckResult(
                "open_positions",
                True,
                f"{count} open or pending positions, limit {limit}",
                observed,
                {"max_open_positions": limit},
            )
        return CheckResult(
            "open_positions",
            False,
            f"position limit reached: {count} of {limit}",
            observed,
            {"max_open_positions": limit},
        )

    def _sizing(
        self,
        p: OrderProposal,
        pf: PortfolioState,
        m: MarketState,
        sm: SymbolMarket,
        price: float,
    ) -> list[CheckResult]:
        c = self.config
        equity = pf.equity
        out: list[CheckResult] = []

        def cap(name: str, qty: int, message: str, observed: dict, limit: dict) -> None:
            ok = qty >= 1
            out.append(
                CheckResult(
                    name,
                    ok,
                    f"{message}: at most {qty} shares" if ok else f"{message}: no room (0 shares)",
                    observed,
                    limit,
                    max_qty=qty,
                )
            )

        if p.stop is not None:
            per_share = abs(price - p.stop)
            budget = equity * c.max_risk_per_trade_pct
            cap(
                "risk_per_trade",
                floor_qty(budget / per_share),
                f"risk ${per_share:.4f}/share against ${budget:,.2f} budget",
                {"risk_per_share": per_share, "risk_budget": budget, "equity": equity},
                {"max_risk_per_trade_pct": c.max_risk_per_trade_pct},
            )

        if p.stop is not None:
            committed, unknown = 0.0, []
            for sym, h in sorted(pf.holdings.items()):
                if h.qty == 0:
                    continue
                risk = h.open_risk
                if risk is None:
                    # No known stop: count the whole position at risk (conservative).
                    unknown.append(sym)
                    risk = h.market_value
                committed += risk
            for o in pf.pending:
                if o.intent is not OrderIntent.OPEN:
                    continue
                if o.stop is not None and math.isfinite(o.stop):
                    committed += max(0.0, (o.price - o.stop) * o.qty)
                else:
                    unknown.append(o.symbol)
                    committed += o.value
            budget = equity * c.max_portfolio_risk_pct
            per_share = abs(price - p.stop)
            room = budget - committed
            cap(
                "portfolio_risk",
                floor_qty(room / per_share),
                f"open risk ${committed:,.2f} of ${budget:,.2f} portfolio budget",
                {
                    "open_risk": committed,
                    "risk_per_share": per_share,
                    "equity": equity,
                    "positions_without_known_stop": unknown,
                },
                {"max_portfolio_risk_pct": c.max_portfolio_risk_pct},
            )

        cap(
            "position_size",
            floor_qty(equity * c.max_position_pct / price),
            f"position value limit ${equity * c.max_position_pct:,.2f}",
            {"price": price, "equity": equity},
            {"max_position_pct": c.max_position_pct},
        )

        gross = pf.gross_exposure
        pending_open = sum(o.value for o in pf.pending if o.intent is OrderIntent.OPEN)
        multiplier = m.regime_exposure_multiplier
        if not (math.isfinite(multiplier) and 0 <= multiplier <= 1):
            multiplier = 0.0  # an invalid multiplier never loosens anything
        limit_pct = c.max_gross_exposure_pct * multiplier
        room = equity * limit_pct - gross - pending_open
        cap(
            "gross_exposure",
            floor_qty(room / price),
            f"gross exposure room ${max(room, 0.0):,.2f}",
            {
                "gross_exposure": gross,
                "pending_entries": pending_open,
                "equity": equity,
                "regime": m.regime,
                "regime_exposure_multiplier": multiplier,
            },
            {"max_gross_exposure_pct": c.max_gross_exposure_pct, "effective_pct": limit_pct},
        )

        sector = m.sectors.get(p.symbol) or "unknown"
        in_sector = sum(
            h.market_value
            for s, h in pf.holdings.items()
            if h.qty != 0 and (m.sectors.get(s) or "unknown") == sector
        ) + sum(
            o.value
            for o in pf.pending
            if o.intent is OrderIntent.OPEN and (m.sectors.get(o.symbol) or "unknown") == sector
        )
        room = equity * c.max_sector_exposure_pct - in_sector
        cap(
            "sector_exposure",
            floor_qty(room / price),
            f"sector {sector} exposure room ${max(room, 0.0):,.2f}",
            {"sector": sector, "sector_value": in_sector, "equity": equity},
            {"max_sector_exposure_pct": c.max_sector_exposure_pct},
        )

        members, cluster_value = self._cluster(p.symbol, pf, sm, m)
        room = equity * c.max_correlated_exposure_pct - cluster_value
        cap(
            "correlated_exposure",
            floor_qty(room / price),
            f"correlated exposure room ${max(room, 0.0):,.2f}",
            {"cluster": members, "cluster_value": cluster_value, "equity": equity},
            {
                "max_correlated_exposure_pct": c.max_correlated_exposure_pct,
                "correlation_threshold": c.correlation_threshold,
                "lookback_days": c.correlation_lookback_days,
                "min_observations": self.min_correlation_obs,
            },
        )

        adv = sm.avg_daily_volume if _finite_positive(sm.avg_daily_volume) else 0.0
        cap(
            "participation",
            floor_qty(c.max_participation_of_adv * adv),
            f"{c.max_participation_of_adv:.2%} of {adv:,.0f} average daily shares",
            {"avg_daily_volume": adv},
            {"max_participation_of_adv": c.max_participation_of_adv},
        )

        factor = 1 + c.buying_power_buffer_pct
        pending_cost = pending_open * factor
        room = pf.buying_power - pending_cost
        cap(
            "buying_power",
            floor_qty(room / (price * factor)),
            f"buying power ${max(room, 0.0):,.2f} after pending entries",
            {"buying_power": pf.buying_power, "pending_cost": pending_cost, "price": price},
            {"buffer_pct": c.buying_power_buffer_pct},
        )
        return out

    def _cluster(
        self, symbol: str, pf: PortfolioState, sm: SymbolMarket, m: MarketState
    ) -> tuple[list[dict], float]:
        """Positions and pending entries whose returns move with ``symbol``.

        A correlation that cannot be measured (too little overlapping history)
        is treated as correlated, so missing data never loosens the limit.
        Direction is ignored: a short counts like a long.
        """
        others: Iterable[tuple[str, float]] = [
            (s, h.market_value) for s, h in sorted(pf.holdings.items()) if h.qty != 0
        ] + [
            (o.symbol, o.value)
            for o in sorted(pf.pending, key=lambda o: o.symbol)
            if o.intent is OrderIntent.OPEN
        ]
        members, total = [], 0.0
        for other, value in others:
            if other == symbol:
                continue
            rho = correlation(sm.returns, m.symbol(other).returns, self.min_correlation_obs)
            if rho is None or reached(rho, self.config.correlation_threshold):
                members.append({"symbol": other, "correlation": rho, "value": value})
                total += value
        return members, total

    # -- reduce-only orders ------------------------------------------------------------

    def _close_position(self, p: OrderProposal, pf: PortfolioState) -> CheckResult:
        h = pf.holding(p.symbol)
        if h is None:
            return CheckResult(
                "close_position", False, f"no open position in {p.symbol} to close", {}
            )
        closes = (h.qty > 0 and p.side is OrderSide.SELL) or (h.qty < 0 and p.side is OrderSide.BUY)
        observed = {"held_qty": h.qty, "side": p.side.value}
        if not closes:
            return CheckResult(
                "close_position",
                False,
                f"a {p.side.value} order does not reduce a position of {h.qty}",
                observed,
            )
        return CheckResult(
            "close_position",
            True,
            f"reduces the position of {h.qty}",
            observed,
            max_qty=abs(h.qty),
        )
