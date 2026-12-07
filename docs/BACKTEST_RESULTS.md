# Backtest Results on Real Market Data

**Category: backtested.** These are historical simulations. They are not
paper-trading or live results and are never combined with them
(PAPER_TRADING_VALIDATION.md §1). A backtest is not a forecast.

Run date: 2026-12-07. Data: Alpaca, **IEX feed**, daily bars, all-adjusted,
ingested by `trading ingest bars`. Every number below can be reproduced with
the commands in §5 against the same data. The data fingerprint is
`de437b9a4df65ba3…`.

## 1. Setup

| Item | Value |
|---|---|
| Period | 2021-08-02 – 2026-12-04 (1,343 sessions); warm-up from 2019-09-19 where data exists |
| Universe | the 20 configured large caps (`config/trading.yaml`), long only |
| Capital | $100,000 |
| Costs | 2 bps half-spread + 3 bps slippage + impact `10 bps × √(shares/ADV)`; commission `max($1, $0.005/share)` |
| Fills | decisions at the close, market-on-open fills the next session |
| Risk | the production risk engine and limits: 0.5 % risk per trade, 2 % open risk, 5 positions, sector 40 %, correlation 25 %, halts at 1.5 %/8 % (backtest: 2 % daily close-to-close) |
| Exits | the shared exit policy (trailing, trend, time, regime) |
| Parameters | strategy defaults, **not tuned on this data** |

## 2. Full-period comparison (`trading backtest compare`)

| Strategy | Trades | Total return | CAGR | Sharpe | Max DD | Profit factor | Win rate | Avg gross exposure |
|---|---|---|---|---|---|---|---|---|
| trend_following | 467 | +18.0 % | 3.2 % | 0.90 | 4.8 % | 1.42 | 44 % | 20 % |
| relative_strength | 538 | +19.9 % | 3.5 % | 0.75 | 6.1 % | 1.29 | 42 % | 23 % |
| breakout | 227 | +15.6 % | 2.8 % | 0.75 | 5.4 % | 1.33 | 46 % | 17 % |
| momentum | 1,035 | +16.1 % | 2.8 % | 0.62 | 6.4 % | 1.19 | 44 % | 25 % |
| volume | 110 | +7.6 % | 1.4 % | 0.52 | 4.5 % | 1.37 | 44 % | 10 % |
| mean_reversion | 30 | +0.4 % | 0.1 % | 0.12 | 0.8 % | 1.17 | 53 % | 1 % |
| ma_crossover | 212 | +0.8 % | 0.2 % | 0.06 | 8.0 % | 1.02 | 38 % | 13 % |
| pullback | 110 | **−5.8 %** | −1.1 % | −0.60 | 8.1 % | 0.65 | 26 % | 4 % |
| *Benchmark: SPY buy & hold* | — | +77.0 % | 11.3 % | 0.72 | 24.5 % | — | — | 100 % |
| *Benchmark: equal-weight universe* | — | +128.9 % | 16.8 % | 1.11 | 17.2 % | — | — | 99 % |

Reading:
- No strategy came close to the benchmarks' absolute returns. Most of the gap
  comes from exposure: the risk limits keep only 10–25 % of capital invested on
  average. Drawdowns are correspondingly small.
- trend_following has a higher full-period Sharpe than SPY (0.90 vs 0.72) at a
  fifth of the drawdown, but see §3: this does not hold out of sample.
- pullback lost money and should not be enabled without further work.
- The equal-weight benchmark, built from today's mega caps, shows how large the
  survivorship bias in this universe is (§4).

## 3. Walk-forward, out of sample (`trading backtest walk-forward`)

The three best full-period strategies, 6 test windows each, defaults only.

| Strategy | OOS trades | OOS return | OOS Sharpe | Mean in-sample Sharpe | Verdict |
|---|---|---|---|---|---|
| trend_following | 301 | +5.2 % | 0.48 | 1.18 | **rejected**: degraded more than the 50 % allowed |
| breakout | 141 | +5.0 % | 0.47 | 1.04 | **rejected** |
| relative_strength | 324 | +2.2 % | 0.18 | 0.88 | **rejected** |

Per-window returns flip sign (e.g. trend_following: +2.2, +1.2, +1.6, −1.0,
+2.4, −1.3 %). **No strategy passes the platform's own out-of-sample rules.**
They are weak positive edges at best, at the size of the cost assumptions.

## 4. Known biases and data limits
- **Survivorship bias**: the universe is today's large caps. Companies that fell
  out of the index are missing, so results are biased upward.
- **IEX volume**: the free feed reports IEX-only volume, a few percent of the
  consolidated tape. Liquidity, participation and impact costs are computed from
  it. For these mega caps the limits still pass, but the impact cost is
  overstated.
- **No sector or listing data** (instruments are routed to Polygon, which has no
  key here). All positions share one "unknown" sector bucket capped at 40 %.
  This is conservative.
- **No earnings dates** (routed to Finnhub, which has no key here). The earnings
  exit never triggered.
- **One stray SPY bar** from 2018-11-01 before the feed's continuous history,
  reported as a data-quality warning. It does not affect this period.
- ~5 years is one market cycle and includes the 2022 bear market.
- Costs are estimates, not calibrated against fills.

## 5. Reproduce

```bash
trading ingest bars --timeframe 1Day --start 2016-01-01 --mode full
trading backtest compare --start 2021-08-02 --end 2026-12-04
trading backtest walk-forward trend_following --start 2021-08-02 --end 2026-12-04
```

## 6. Implications
- This is no reason to expect profits in paper or live trading. It is a reason
  to run the paper program with conservative expectations, and to treat the
  paper record as the evidence that matters.
- Candidates for improvement, each to be validated out of sample before use:
  a point-in-time universe, consolidated (SIP) data, sector data, and fewer,
  better-tested strategies (disable `pullback`).
