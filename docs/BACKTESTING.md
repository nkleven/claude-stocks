# Backtesting

A backtest replays a strategy over **bars already stored in the database** and
simulates the orders it would have placed. It is a research tool, not a
forecast. A backtest result says how a set of rules would have behaved on
past data under the stated cost and fill assumptions, and nothing more. Those
assumptions are estimates, so treat every figure with suspicion until it has
held up out of sample, in paper trading, and against real fills.

Nothing in this module places orders, changes `config/trading.yaml`, enables a
strategy or changes a risk limit. Parameter overrides and grids are research
inputs that are stored with the result.

Contents: [how a backtest runs](#how-a-backtest-runs) ·
[fills and costs](#fills-and-costs) · [position rules](#position-rules) ·
[metrics](#metrics) · [benchmarks](#benchmarks) ·
[walk-forward](#walk-forward-evaluation) · [comparison](#strategy-comparison) ·
[provenance](#provenance-every-figure-carries-its-context) ·
[running one](#running-a-backtest) · [configuration](#configuration) ·
[limitations](#limitations)

## How a backtest runs

1. **Validate the request**: the strategy exists; the parameters pass the
   strategy's own schema; daily bars only; the end date is a *completed*
   session; there are at least two sessions; at most 500 symbols. Invalid
   requests are refused before anything is queued.
2. **Load stored bars** from the warm-up start (the strategy's
   `lookback_bars` plus the volume window before the first session) to the
   last session's close. Bars come only from `price_bars`. There is no other
   input path, so a backtest cannot run on data that was never ingested.
3. **Generate signals** at each session's close, using the same code path as
   live signal generation: `strategy.run(context)` on a `MarketContext` that
   holds only bars with `available_at <= decision time`, trimmed to
   `strategy.lookback_bars`. A test checks that the backtest signal for a
   date equals the signal `SignalService` stores for that date.
4. **Simulate the portfolio** session by session (below).
5. **Compute metrics and benchmarks**, then **persist** the result with its
   data provenance, costs and assumptions. Audit events record
   `backtest.requested`, `backtest.completed` and `backtest.failed`.

Strategies never see the simulator, the portfolio or any bar after the
decision time. A strategy that tries to read the future gets either no data
or a `LookAheadError`. Tests confirm that a "peeking" strategy produces no
trades and that a history built with leaked rows is refused.

### Order of events in each session

| Step | What happens |
|---|---|
| Open | Positions in symbols whose data ended are closed. Exit orders from the previous close fill at the open. Entry orders fill at the open in order of confidence (highest first, ties by symbol), with the quantity reduced if cash is short. An entry is **cancelled** if the open is already at or beyond its stop or target, or the symbol has no bar that day. |
| During the session | Stops and targets are checked against the bar (see [fills](#fills-and-costs)). |
| Close | Positions are marked at the close and the equity point is recorded. |
| Decision | Signals are generated at the close. SELL closes a held position; BUY opens one if the [position rules](#position-rules) allow. Orders fill at the **next** session's open, never at the close that produced the signal. |
| End | Positions still open are sold at the final close, with costs (`end_of_backtest`). |

## Fills and costs

| Event | Fill price |
|---|---|
| Market entry/exit | next open ± (half-spread + slippage + impact) |
| Stop hit during the session (low ≤ stop) | stop price less market costs (`stop`) |
| Gap through the stop (open ≤ stop) | the open, less costs (`stop_gap`) |
| Target reached (high ≥ target × (1 + half-spread)) | the target, commission only (`target`) |
| Gap through the target (open ≥ target) | the target, no price improvement (`target_gap`) |
| Bar reaches both stop and target | the stop is assumed to fill first |

Market orders pay, in basis points of price:

```
half_spread_bps + slippage_bps + impact_coefficient_bps × sqrt(shares / ADV)
```

where ADV is the average daily share volume over `risk.liquidity_lookback_days`
sessions, using only sessions completed before the order. Commission per order is
`max(commission_min_per_order, commission_per_share × shares + commission_pct
× notional)`. **The default costs are estimates, not measurements.** Calibrate
them against paper-trading fills (Phase 6) before relying on results.

A known-answer test shows that on a constant-price series every round trip
loses exactly its costs and nothing else: in the test, 100 shares bought at
100.10 + $1 and sold at 99.90 − $1 lose $22.00, and the next trade (99 shares,
because equity fell) loses $21.80.

## Risk limits and halts

Every entry and exit is evaluated by the Phase 4 risk engine
([RISK_ENGINE.md](RISK_ENGINE.md)) with the limits in the `risk:` section, the
same code and limits as for live orders: risk per trade (volatility-adjusted
sizing), position size, gross exposure, correlated exposure, open positions,
daily order count, liquidity, ADV participation, buying power, stop-loss
present and on the correct side, duplicate orders, and the daily-loss and
drawdown limits. Whole shares only; cash can never go negative (enforced by an
assertion).

- Orders are evaluated at a session's close against that close and fill at the
  next open (market-on-open), so the trading window and the kill switch do not
  apply in a simulation.
- Entries are evaluated in order of signal confidence; each approved entry is
  pending for the next, and pending exits do not free capacity.
- **Halts.** Daily loss is measured from the previous close to this close and
  drawdown from the highest close. Reaching either limit halts new entries
  (exits continue). A simulated halt clears per
  `backtest.daily_loss_halt_reset` (default `next_session`: the daily limit
  applies per session) and `backtest.drawdown_halt_reset` (default `never`:
  like a live drawdown halt waiting for an administrator, the rest of the
  backtest takes no new positions). A drawdown reset re-bases the peak to the
  previous close. Halts and resets are stored in `risk_events` and summarised
  in `warnings`.

**Long only.** SELL closes a held long. Shorting is not simulated, even if
`risk.allow_short` is set (the assumptions list says so when it is).

Every rejected, reduced, cancelled or ignored order is counted in
`order_stats`: `risk_rejected_<check>` and `risk_reduced_by_<check>` for
entries (for example `risk_rejected_open_positions`,
`risk_reduced_by_gross_exposure`), `exit_rejected_<check>`, `halt_daily_loss`,
`halt_drawdown`, `decisions_while_halted`, and fill-level counts such as
`entry_cancelled_open_at_or_below_stop` and `sell_ignored_no_position`.

## Metrics

All returns are measured from the initial capital. Annualization uses 252
sessions.

| Metric | Definition |
|---|---|
| `total_return`, `cagr` | final / initial − 1; compounded annual growth |
| `volatility` | standard deviation of daily returns (ddof = 1) × √252 |
| `sharpe` | mean daily excess return / standard deviation × √252 |
| `sortino` | mean daily excess return / downside deviation × √252 |
| `max_drawdown`, `max_drawdown_sessions` | largest fall from a running peak (the peak includes the initial capital) and its length |
| `trades`, `wins`, `losses`, `win_rate` | closed round trips; a win has net P&L > 0 |
| `profit_factor` | gross wins / gross losses (net of costs) |
| `avg_win`, `avg_loss`, `expectancy` | dollars per trade, net of costs |
| `avg_trade_return`, `best_trade_return`, `worst_trade_return`, `avg_bars_held` | per trade |
| `total_commission`, `total_slippage_cost`, `net_pnl` | dollars |
| `time_in_market`, `avg_gross_exposure`, `max_positions` | exposure |
| `vs_benchmark` | excess return, beta and correlation of daily returns versus SPY |

A ratio whose denominator is zero (no variation, no losing trade) is reported
as `null`, never as infinity or a made-up number.

## Benchmarks

Each result is compared with two buy-and-hold portfolios over the same
sessions and with the same cost model:

- **SPY** (the configured `universe.benchmark`), and
- **an equal-weight portfolio of the backtest's symbols**.

Both buy at the first session's open and sell at the final close, with
costs. The strategy can trade from the second session's open at the earliest,
so the benchmarks are invested one session longer. If the benchmark has no
stored bars, the comparison is reported as unavailable, not estimated.

## Walk-forward evaluation

A single backtest on a full history is in-sample: if the parameters were
chosen by looking at that history, its figures are optimistic. Walk-forward
evaluation reduces (but does not remove) this bias:

1. The range is split into rolling windows of `train_sessions` followed by
   `test_sessions`, advancing by `test_sessions`. Sessions after the last
   complete test window are not evaluated, and a warning says so.
2. In each training window, every parameter combination in the grid is
   backtested. The combination with the best `selection_metric` among those
   with at least `min_train_trades` trades is chosen. If none qualifies, the
   first combination is used and is marked not eligible.
3. The chosen combination is backtested on the following test window, which
   it has never seen. Each window starts flat and is liquidated at its end.
4. The test windows are chained into one **out-of-sample** equity curve.
   `metrics` are computed from it alone (`"sample": "out_of_sample"`).
5. **Rejection rules** (`backtest.walk_forward.rejection`). A strategy is
   `rejected` if any of these holds:
   - fewer than `min_oos_trades` out-of-sample trades (too few to judge);
   - out-of-sample Sharpe below `min_oos_sharpe`, or undefined;
   - out-of-sample Sharpe below the mean in-sample Sharpe × (1 −
     `max_sharpe_degradation`);
   - out-of-sample max drawdown above `max_oos_drawdown_pct`.

   Otherwise the verdict is `not_rejected`. **That means only that these
   tests did not reject the strategy. It is not evidence of an edge and not
   an approval to trade.**
6. `trials` records how many in-sample configurations were evaluated
   (combinations × windows). The more trials, the more likely a good result
   is luck. Grids are capped at `max_param_combinations` (default 24) for this
   reason.

## Strategy comparison

`compare` runs several strategies (default: all enabled) on the same symbols,
dates, capital and costs. The results share a `group_id`, and each one is a
complete stored backtest with its own provenance. A strategy that fails is
recorded as failed and the others still run.

## Provenance: every figure carries its context

Each stored backtest records, and every API response and CLI output that
shows a figure includes:

- the **data range**: first and last session, number of sessions, warm-up
  start, timeframe and price adjustment;
- the **data provenance**: bar counts per provider, symbols with and without
  data, benchmark availability, a SHA-256 **fingerprint of every bar used**
  (timestamps, OHLCV and availability times), and `synthetic_data`, which is
  true when any bar came from a provider whose name starts with `synthetic`;
- the **cost model** with its parameters;
- the **assumptions** in plain language. When the data is synthetic, the first
  assumption is a warning that the figures are not market results;
- the strategy version, parameters and parameter hash, and the SHA-256 of the
  trading config;
- warnings (missing symbols, short histories, uncovered sessions, invalid grid
  combinations).

Results are deterministic: the same request on the same stored bars gives the
same metrics, trades and fingerprint. Tests check this, including when
signal generation runs in parallel processes.

`synthetic_data` only knows the provider label. Bars imported from a CSV file
are labelled `csv`, and the system cannot tell whether that file held real
market data. Check the source of any CSV you import.

## Running a backtest

Ingest bars first (see [SETUP.md](SETUP.md#ingesting-data)). Running needs the
`trader` role; reading needs `viewer`.

### CLI

```bash
# One strategy (parameter overrides are research inputs, not config changes)
trading backtest run breakout --start 2021-01-04 --end 2024-06-28 \
    --symbols AAPL,MSFT,JPM --param channel=30

# Walk-forward with a parameter grid (2 values x 2 values = 4 combinations)
trading backtest walk-forward breakout --start 2016-01-04 --end 2024-06-28 \
    --grid channel=20,55 --grid stop_atr=2,3

# Compare strategies on the same data and costs (default: all enabled)
trading backtest compare --start 2021-01-04 --end 2024-06-28 --strategies breakout,momentum

trading backtest list                       # no figures; use show
trading backtest show 12 --trades 20 --equity
```

The JSON output always includes the data range, provenance, costs and
assumptions. When the data is synthetic, the warning is also printed to
stderr.

### API

| Method and path | Role | Purpose |
|---|---|---|
| `POST /api/v1/backtests` | trader | queue one backtest; returns a job (`202`) |
| `POST /api/v1/backtests/walk-forward` | trader | queue a walk-forward evaluation |
| `POST /api/v1/backtests/compare` | trader | queue a comparison |
| `GET /api/v1/jobs/{job_id}` | viewer | poll the job; `run_id` is the backtest id |
| `GET /api/v1/backtests` | viewer | list (filters: `strategy`, `kind`, `group_id`, `status`) |
| `GET /api/v1/backtests/{id}` | viewer | full result: metrics, benchmarks, windows, statistics |
| `GET /api/v1/backtests/{id}/trades` | viewer | simulated trades |
| `GET /api/v1/backtests/{id}/equity` | viewer | equity curve (out-of-sample only for walk-forward) |

```json
POST /api/v1/backtests/walk-forward
{
  "strategy": "breakout",
  "start": "2016-01-04",
  "end": "2024-06-28",
  "symbols": ["AAPL", "MSFT"],
  "param_grid": {"channel": [20, 55]},
  "train_sessions": 504,
  "test_sessions": 126
}
```

Invalid requests return `400` (for example an unknown strategy, an end date
after the last completed session, invalid parameters or a grid that is too
large) or `422` (malformed body) and are not queued.

## Configuration

`backtest:` in `config/trading.yaml` (validated at startup; unknown keys are
errors):

| Key | Default | Meaning |
|---|---|---|
| `initial_capital` | 100000 | default starting capital |
| `costs.*` | see [fills](#fills-and-costs) | cost model (estimates) |
| `daily_loss_halt_reset` | next_session | when a simulated daily-loss halt clears (`next_session` or `never`) |
| `drawdown_halt_reset` | never | when a simulated drawdown halt clears (`never` or `next_session`) |
| `risk_free_rate` | 0.0 | annual rate for Sharpe and Sortino |
| `signal_workers` | 1 | processes for signal generation (results are identical) |
| `walk_forward.train_sessions` / `test_sessions` | 504 / 126 | window lengths |
| `walk_forward.selection_metric` | sharpe | `sharpe`, `sortino` or `total_return` |
| `walk_forward.min_train_trades` | 10 | minimum trades for a combination to be selectable |
| `walk_forward.max_param_combinations` | 24 | grid size cap |
| `walk_forward.rejection.*` | 30 trades, Sharpe 0.0, 50 % degradation, 20 % drawdown | rejection rules |

## Limitations

- **No result in this repository comes from market data.** All tests use
  synthetic price paths and check correctness only. No strategy has been
  shown to be profitable, and the default strategies may have no edge after
  costs.
- **Costs are uncalibrated estimates.** Real spreads, slippage and impact vary
  by symbol, time and order size.
- **Survivorship bias**: the universe is today's list of symbols, so companies
  that were delisted or dropped out are missing. This biases results upward.
- **Adjusted prices**: returns include corporate actions, but past price levels
  differ from the prices actually traded, so per-share commissions are
  approximate.
- **Daily bars only**: no intraday path within a bar, so the stop-first rule
  for bars that touch both levels is an assumption, not an observation.
- **Halts are simulated at session closes only**: an intraday loss that
  recovers by the close never halts a backtest, and resets follow the
  configured policy rather than a person's judgement.
- **Walk-forward is not a guarantee**: repeated research on the same history
  is itself a form of overfitting that no single run can detect. `trials`
  counts the configurations tried within one run only.
- **Benchmarks** are invested one session longer than the strategy can be.
