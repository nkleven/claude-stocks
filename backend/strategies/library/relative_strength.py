from __future__ import annotations

import pandas as pd
from pydantic import Field

from backend.strategies import indicators as ind
from backend.strategies.base import (
    Check,
    FixedTargetParams,
    Signal,
    Strategy,
    StrategyOutput,
    fmt,
    last,
    pct,
)
from backend.strategies.context import MarketContext


class RelativeStrengthParams(FixedTargetParams):
    lookback: int = Field(default=63, ge=10, le=252)
    top_n: int = Field(default=3, ge=1, le=50)
    bottom_n: int = Field(default=3, ge=0, le=50)
    trend_sma: int = Field(default=50, ge=5, le=400)
    min_universe: int = Field(default=5, ge=2, le=1000)
    stop_atr: float = Field(default=2.5, ge=0.5, le=10.0)


class RelativeStrengthStrategy(Strategy):
    """Cross-sectional relative strength against the benchmark.

    Ranks the universe by ``lookback``-bar return relative to the benchmark. BUY
    the ``top_n`` names that also beat the benchmark, rose in absolute terms and
    trade above their moving average; SELL the ``bottom_n`` mirror cases. The
    ranking only covers symbols with fresh, sufficient data at the decision
    time. With a static universe list this is subject to survivorship bias.
    Confidence is the distance of the rank from the middle (top or bottom = 1):
    a heuristic.
    """

    name = "relative_strength"
    version = "1"
    description = "Leaders vs the benchmark over ~3 months, ranked across the universe."
    Params = RelativeStrengthParams
    params: RelativeStrengthParams

    @property
    def required_bars(self) -> int:
        p = self.params
        return max(p.lookback + 1, p.trend_sma, p.atr_period + 1)

    def evaluate(self, symbol: str, bars: pd.DataFrame, context: MarketContext) -> Signal:
        raise NotImplementedError("relative strength is evaluated across the universe in run()")

    def run(self, context: MarketContext) -> StrategyOutput:
        p = self.params
        out = StrategyOutput()
        symbols = [s for s in context.symbols if s != context.benchmark]
        bench = context.benchmark_close()
        bench_problem = None
        if context.benchmark is None:
            bench_problem = "no benchmark configured"
        elif bench is None or len(bench) < p.lookback + 1:
            bench_problem = f"benchmark {context.benchmark} has insufficient history"
        elif context.freshness(context.benchmark).is_stale:
            bench_problem = f"benchmark {context.benchmark} data is stale"
        if bench_problem is not None:
            for symbol in symbols:
                out.signals.append(self.hold(symbol, context, context.bars(symbol), bench_problem))
            return out
        assert bench is not None

        ranked: list[tuple[str, float, dict, pd.DataFrame, float]] = []
        for symbol in symbols:
            try:
                bars = context.bars(symbol)
                gate = self.data_gate(context, symbol, bars)
                if gate is not None:
                    out.signals.append(gate)
                    continue
                c = bars["close"].astype(float)
                rs = last(ind.relative_strength(c, bench, p.lookback)["rs_return"])
                own = last(ind.rate_of_change(c, p.lookback))
                trend = last(ind.sma(c, p.trend_sma))
                snap = {
                    "close": float(c.iloc[-1]),
                    "relative_return": rs,
                    "return": own,
                    f"sma_{p.trend_sma}": trend,
                }
                if rs is None or own is None or trend is None:
                    out.signals.append(
                        self.hold(
                            symbol,
                            context,
                            bars,
                            f"benchmark bars missing within the {p.lookback}-bar window",
                            snap,
                        )
                    )
                    continue
                ranked.append((symbol, rs, snap, bars, self.atr(bars)))
            except Exception as exc:
                out.errors[symbol] = f"{type(exc).__name__}: {exc}"

        if len(ranked) < p.min_universe:
            for symbol, _, snap, bars, _ in ranked:
                reason = f"only {len(ranked)} symbols could be ranked, need {p.min_universe}"
                out.signals.append(self.hold(symbol, context, bars, reason, snap))
            return out

        ranked.sort(key=lambda r: (-r[1], r[0]))
        n = len(ranked)
        for rank, (symbol, rs, snap, bars, atr) in enumerate(ranked, start=1):
            try:
                own, close = snap["return"], snap["close"]
                trend = snap[f"sma_{p.trend_sma}"]
                snap = {**snap, "rank": float(rank), "ranked_symbols": float(n)}
                position = f"rank {rank}/{n} by {p.lookback}-bar return vs {context.benchmark}"
                relative = f"relative return {pct(rs)}"
                own_text = f"own return {pct(own)}"
                long = [
                    Check(f"{position} (needs top {p.top_n})", rank <= p.top_n),
                    Check(f"{relative} (needs > 0)", rs > 0),
                    Check(f"{own_text} (needs > 0)", own > 0),
                    Check(f"close {fmt(close)} above SMA{p.trend_sma} {fmt(trend)}", close > trend),
                ]
                short = [
                    Check(
                        f"{position} (needs bottom {p.bottom_n})",
                        p.bottom_n > 0 and rank > n - p.bottom_n,
                    ),
                    Check(f"{relative} (needs < 0)", rs < 0),
                    Check(f"{own_text} (needs < 0)", own < 0),
                    Check(f"close {fmt(close)} below SMA{p.trend_sma} {fmt(trend)}", close < trend),
                ]
                percentile = 1.0 - (rank - 1) / (n - 1)
                out.signals.append(
                    self.signal_from(
                        symbol,
                        context,
                        bars,
                        long,
                        short,
                        atr=atr,
                        confidence=abs(percentile - 0.5) * 2,
                        indicators=snap,
                    )
                )
            except Exception as exc:
                out.errors[symbol] = f"{type(exc).__name__}: {exc}"
        return out
