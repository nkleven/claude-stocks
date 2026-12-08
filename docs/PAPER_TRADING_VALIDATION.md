# Paper-Trading Validation

**Status as of 2026-12-07: not started.** There is **no** paper-trading track
record. On 2026-12-07 the system connected to the Alpaca **paper** account for
the first time: it read the account, reconciled (no positions, no
discrepancies) and ingested market data. It placed no orders. The 90-day
program needs a continuously running worker, which this ephemeral build
environment cannot host. Every trade the test suite produces runs against the in-process
`SimulatedBroker` on synthetic bars. Those results are reported in their own
`simulated` category, which this program never counts.

The [historical worker replay](REPLAY.md) checks automation in an isolated
simulated account, including transient outages and crash recovery. Even a
passing 60-session replay contributes **zero** real paper days or trades here.

Passing this program would not guarantee or predict live profitability. It does
**not** enable live trading. Live trading needs all of the following:
- the environment gates: `TRADING_MODE=live`, `LIVE_TRADING_ENABLED=true` and the
  confirmation phrase;
- the live gate's minimum paper record;
- an administrator's explicit, audited authorization.

The system never moves from paper to live trading by itself.

## 1. Result categories (never combined)

| Category | Source | Used for the verdict |
|---|---|---|
| Backtested | `backtests` table: historical simulation with modeled costs | no, reported separately |
| Simulated | round trips against the in-process simulated broker (`broker = simulated`) | no |
| Paper | round trips in a broker's paper account (`mode = paper`, any other broker) | **yes** |
| Live | round trips in a live account, only if ever authorized (`mode = live`) | no, reported separately |

The evaluator (`backend/execution/validation.py`) separates trades by `mode` and
by the broker of the entry order. Each category gets its own statistics. No
figure adds them together.

Within each paper broker, only its current paper run contributes to the active
evaluation: snapshots, trades, filled-order audit completeness, reconciliations
and worker stability are run-scoped. Simulated jobs do not count as real-paper
stability evidence. An administrator's typed reset in **Settings** archives the
old episode and starts duration and trade counts again; cash is not replenished,
and old evidence is retained. Equal timestamps at the reset boundary cannot
combine records. Historical results remain selectable by their positive
`paper_run_id` in the trading record/report APIs. A reset does not alter the
live authorization gate or make the new run validated.

## 2. Criteria (`paper_trading.validation` in `config/trading.yaml`)

| # | Criterion | Requirement | If not enough data |
|---|---|---|---|
| 1 | Duration | ≥ 90 calendar days between the first and latest paper account snapshot | extend testing |
| 2 | Sample size | ≥ 100 closed round trips (target); **trades are never forced** | extend testing |
| 3 | Expectancy | mean P&L per trade **after modeled costs** > $0; no verdict below 30 trades | extend testing |
| 4 | Drawdown | peak-to-trough paper equity drawdown ≤ 8 % | — |
| 5 | Execution and risk integrity | no critical discrepancy in the latest reconciliation (position mismatch, missing stop, untracked position, refused snapshot …) | — |
| 6 | Reconciliation | ≥ 98 % of reconciliations succeed | — |
| 7 | Audit completeness | every filled entry/exit order has a risk decision, a strategy and a signal reference | — |
| 8 | Stability | ≤ 5 % of worker jobs fail | — |

**Modeled costs** are added on top of the paper fills, because paper fills do
not reflect real execution. They are commission on both legs plus half-spread
and slippage on both legs, all from `backtest.costs`. The costs are
conservative estimates, not measurements, and are not calibrated against real
fills yet.

**Verdicts:**
- `insufficient_data`: keep testing.
- `failing`: a criterion with enough data failed. Investigate before continuing.
- `criteria_met`: all criteria pass. This is necessary for an administrator to
  consider live trading, but it is not sufficient and not a guarantee.

## 3. How to run it

```
trading live validation --write reports/paper_validation.md
```
`GET /api/v1/trading/validation` returns the same report (viewer role).

The program and the live gate's simpler minimums (`min_trading_days`,
`min_closed_trades`) are both shown. The live gate is the hard technical
precondition for an authorization. This program is the review standard an
administrator should apply before authorizing.

## 4. Procedure for the operator

1. Configure Alpaca **paper** keys (`ALPACA_API_KEY_ID`/`ALPACA_API_SECRET_KEY`,
   `BROKER=alpaca`, `TRADING_MODE=paper`). Never use live keys in a paper
   deployment.
2. Ingest at least 2 years of daily history for the universe and the index and
   sector ETFs. Record the regime.
3. Run backtests and walk-forward validation per strategy. Keep the reports as
   the **backtested** category.
4. Train the 2/5/10 suite, validate it, have an administrator approve and
   promote it (optional: strategies work without models).
5. Run the worker continuously for ≥ 90 calendar days. Review daily reports,
   reconciliation discrepancies and notifications. Fix any execution or
   risk-management bug before counting further days.
6. Evaluate weekly. If after 90 days there are fewer than 100 trades, extend
   testing rather than loosening entry rules.
7. Archive the final report with the configuration hash (`config_sha256`).

## 5. Current results

| Category | Closed trades | Net P&L after modeled costs | Notes |
|---|---|---|---|
| Backtested (real data) | see [BACKTEST_RESULTS.md](BACKTEST_RESULTS.md) | — | 2021-08 to 2026-12, IEX data; no strategy passes walk-forward |
| Simulated | test fixtures only | — | synthetic bars; not evidence of anything |
| Paper | **0** | — | not started |
| Live | **0** | — | not authorized |

No performance claim is made anywhere in this repository.
