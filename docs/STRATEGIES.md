# Indicators and Strategies

Strategies turn stored market data into **signals**: proposals to buy, sell or
hold, each with an entry, stop-loss, target, a heuristic confidence score and a
plain-language reason. A signal is not an order. Nothing in Phase 2 trades, and
from Phase 4 every actionable signal must pass the independent risk engine
before anything is traded.

> **No strategy here is known to be profitable.** The rules are standard
> technical-analysis setups with textbook default parameters. They are tested
> for correct, look-ahead-free behaviour on synthetic price paths, which says
> nothing about returns. Phase 3 backtests (walk-forward, with costs and
> out-of-sample rejection rules) are the first real evaluation, and even a good
> backtest does not predict future results.

## How signals are produced

1. **Decision time (`as_of`).** Either an explicit timestamp, the close of a
   completed session (`--date`), or now.
2. **Point-in-time data.** For each symbol the service loads only bars whose
   `available_at <= as_of` (a daily bar becomes available at that session's
   close, 13:00 ET on early-close days). The `MarketContext` handed to
   strategies refuses to hold any later row (`LookAheadError`).
3. **Warm-up.** Each strategy declares the bars it needs (`required_bars`) and
   receives a window of exactly `lookback_bars = required_bars + 250` bars.
   The extra 250 let recursive indicators (EMA, Wilder smoothing) converge, and
   the fixed window means a signal depends only on the strategy, its parameters
   and the data. Live generation and backtests use the same window, so they
   produce the same signal for the same decision time
   ([BACKTESTING.md](BACKTESTING.md)).
4. **Data gate.** A symbol gets a HOLD with the reason when it has too little
   history or its latest bar is stale (older than the last completed session).
5. **Rules.** Each strategy checks its long and short conditions. All long
   conditions met → BUY; all short conditions met → SELL; otherwise HOLD, and
   the reason lists every unmet condition with its value.
6. **Levels.** Entry = last close (a reference price; execution prices come
   from live quotes in Phase 6). Stop = entry ∓ `stop_atr` × ATR(14). Target =
   entry ± `reward_risk` × stop distance, except mean reversion, which targets
   the middle Bollinger band and requires a minimum reward/risk.
7. **Indicative size.** `suggested_position_pct` is the position value, as a
   fraction of equity, at which hitting the stop loses
   `risk.max_risk_per_trade_pct` (0.5%), capped at `risk.max_position_pct`.
   The risk engine makes the final sizing decision.
8. **Storage.** Every signal, including HOLDs, is stored with the strategy
   version and a SHA-256 of its parameters, under a `strategy_runs` record that
   holds the config hash, parameters, counts and errors. Re-running the same
   decision time keeps the first stored signals. The database itself rejects
   signals with a stop on the wrong side, prices on a HOLD, a confidence
   outside [0, 1] or a bar later than the decision time.

**SELL** means bearish: exit an existing long, or open a short only where the
risk config allows shorting (`allow_short: false` by default). Backtests are
long only: SELL closes a held position and is otherwise ignored.

**Confidence** is a heuristic strength score in [0, 1], stored with
`confidence_kind = uncalibrated`. It is **not** a probability of profit. Only
Phase 5 models with a calibration step on held-out data may be labelled
`calibrated`.

## Strategies

The paper defaults keep `trend_following`, `breakout`, `relative_strength`,
`momentum` and `volume` enabled; `pullback`, `ma_crossover` and `mean_reversion`
are disabled. **None passed walk-forward**; see [BACKTEST_RESULTS.md](BACKTEST_RESULTS.md).
Paper results gather new evidence rather than demonstrate an expected profit.

All parameters live in `config/trading.yaml` under `strategies:`. Unknown keys
or out-of-range values stop the process at startup.

### Paper performance and optional auto-bench

Authenticated `GET /api/v1/autopilot/strategies` reports closed-trade expectancy
after modeled commission/spread/slippage, win rate, profit factor, realized
drawdown and sample size. Results are separated by broker; simulated results
do not count as actual paper-validation evidence. Trades without a known exit
price are shown separately and do not satisfy the evidence minimum. Drawdown
is the realized strategy P&L curve relative to account equity before its first
measured entry, not intratrade mark-to-market. Without that equity snapshot the
percentage is null. A profit factor without losing trades is also null rather
than a fabricated large number. Fees/impact are not verified execution costs.

`autopilot.auto_disable_strategy` is opt-in (default false). After at least
`strategy_min_closed_trades` priced closed trades (default/minimum 20), it benches
strategies with negative after-cost expectancy or drawdown at/above the smaller
of `strategy_max_drawdown_pct` (default/ceiling 8%) and the account risk limit.
It only blocks entries, checks again immediately before submission, and never
changes risk allocations. Strategy/policy exits and broker stops continue.
Every review has an audit record; each bench transition is notified once.
Already-submitted entry orders are not canceled and may still fill.

A trader can explicitly clear a bench with a reason at
`POST /api/v1/autopilot/strategies/{strategy}/resume`. This starts a new evidence
sample for automatic reviews without erasing the full historical performance.
It does not enable a strategy disabled by configuration or clear any other
control. All strategy-control mutations refuse live mode. Dashboard controls
arrive in the UI layer of the series; this increment is backend-only.

### Signal rules

| Strategy | BUY when (SELL is the mirror image) | Stop / target | Confidence |
|---|---|---|---|
| `momentum` | 126-bar return measured up to 21 bars ago ≥ +10%; close above SMA200; RSI(14) < 75 | 2.5 ATR / 2R | momentum ÷ (volatility × √time), 1 at 3σ |
| `trend_following` | close > SMA200, SMA50 > SMA200 and rising over 20 bars; ADX(14) ≥ 25; +DI > −DI | 3 ATR / 2R | ADX ÷ 50 |
| `ma_crossover` | SMA20 crosses above SMA50 **on the latest bar** (optional EMA, optional volume filter) | 2 ATR / 2R | distance of close from slow MA in 2-ATR units |
| `breakout` | close above the prior 20-bar high on ≥ 1.5× average volume, ≤ 1.5 ATR past the level (no chasing) | 2 ATR / 2R | (relative volume − 1) ÷ 2 |
| `mean_reversion` | close below the lower Bollinger band (20, 2σ); RSI(14) < 30; close still above SMA200 (pullback, not collapse) | 2 ATR / middle band, min 1R | distance outside the band |
| `relative_strength` | in the top 3 of the universe by 63-bar return vs the benchmark; beat the benchmark; positive own return; close above SMA50 | 2.5 ATR / 2R | distance of rank from the middle |
| `volume` | up bar on ≥ 2× average volume closing in the top 25% of its range; OBV above its 20-bar average; close above SMA50 | 2 ATR / 2R | (relative volume − 1) ÷ 4 |

Relative strength ranks only symbols with fresh, sufficient data, needs at
least 5 of them, and holds everything if the benchmark is missing or stale.
With today's static universe list the ranking carries survivorship bias.

### `claude_trader` (experimental, paper only, disabled by default)

`claude_trader` is not a fixed rule. Once per session, after the close, the
worker's market-analysis job sends Claude a point-in-time snapshot of the
scanner's top candidates and of `claude_trader`'s own holdings. Claude returns
one decision per symbol: BUY, SELL or HOLD, with entry, stop, target,
confidence, horizon and a short reason. Code checks every decision before it
is stored; the checks are in `backend/strategies/claude_trader/validation.py`.
During the next session the stored plan becomes signals. The same risk engine,
regime policy, gateway, stops and exit policy as every other strategy then
apply.

| Claude controls (paper only) | Claude cannot touch |
|---|---|
| Which candidates to propose buying, at most `max_new_entries_per_day` a day | Position size: the risk engine sizes every order |
| Stop and target levels, which must be 0.5–4 ATR from entry, long only | Risk limits, halts, the kill switch, the regime policy and the live gate |
| Closing positions that `claude_trader` itself opened | Positions opened by any other strategy |
| HOLD, which is always allowed | Live trading: in live mode it holds and raises a warning |

A BUY re-checks the latest completed bar before it becomes a signal. It is
skipped if the close is already outside Claude's stop or target, or is more
than 2 ATR above the 20-day average. Confidence is stored as *uncalibrated*.
The strategy cannot be backtested, because its decisions come from live API calls.

Parameters (`strategies.claude_trader` in `config/trading.yaml`; unknown keys
and out-of-range values are rejected):

| Key | Default | Range | Meaning |
|---|---|---|---|
| `model` | `claude-opus-5-5` | listed Claude models | the model to call |
| `effort` | `high` | low–max | how hard the model thinks; higher costs more |
| `max_candidates` | 20 | 1–50 | scanner candidates sent each session (plus held symbols) |
| `max_new_entries_per_day` | 2 | 0–5 | the most BUYs accepted per session; 0 means exits only |
| `max_calls_per_day` | 3 | 1–10 | the most API calls per calendar day; only one successful call per session counts |
| `monthly_budget_usd` | 25 | > 0, ≤ 1000 | no more calls this month once the estimated spend reaches this |

**Turning it on:**

1. Save a Claude API key in **Connections**, or set `ANTHROPIC_API_KEY`.
2. Enable the strategy in **Settings**, or set `enabled: true` in YAML and
   restart the worker.

With no key, every symbol is HOLD with the reason "Claude API key not configured".

**Costs** are roughly $0.10–0.40 per session at the defaults. Each call's actual
token usage and estimated cost are stored, and the AI analysis page shows the
month-to-date spend against the budget. As with every strategy here, there is
no promise of profit. Its paper results are new evidence to weigh, not a
demonstrated edge.

## Indicator conventions

Implemented in `backend/strategies/indicators.py` as pure pandas functions:
SMA, EMA, Wilder smoothing, RSI, MACD, rate of change, z-score, Bollinger
Bands, true range, ATR, ADX/±DI, realized volatility, typical price, session
VWAP (intraday, resets each New York session), rolling VWAP (daily), relative
volume, OBV, relative strength vs a benchmark, crossover/crossunder, trend
direction, Donchian channels, breakouts, pivot points, support/resistance.

* **Causal**: the value at bar *t* uses only bars ≤ *t*. Every indicator has a
  test that appending future bars leaves past values unchanged.
* **Pivot points** need *k* bars on each side, so a pivot is reported on the
  bar where it is *confirmed* (k bars later), never where it occurred.
* **Warm-up** values are `NaN`/`None`; nothing is back-filled or extrapolated.
  A gap (NaN) inside a series raises instead of being smoothed over.
* **Seeding**: EMA and Wilder averages start from the simple mean of the first
  *n* values (Wilder/TA-Lib convention): RSI and ATR start at bar *n*, ADX at
  bar 2*n*−1, MACD's signal line at bar slow+signal−2.
* **Relative strength** never forward-fills a missing benchmark bar.
* Reference values are hand-computed in the tests (exact fractions in
  comments) and cross-checked against plain loop implementations.

## Adding a strategy

1. Subclass `Strategy` (see `backend/strategies/library/`), define `name`,
   `version`, `description`, a `Params` model (`extra="forbid"`, bounded
   fields) and `required_bars`, and implement `evaluate` using `Check` and
   `signal_from` so reasons stay explicit.
2. Register it in `backend/strategies/registry.py` and add it, with explicit
   parameters, to `config/trading.yaml`.
3. Add tests: BUY/SELL/HOLD on constructed paths, and it is automatically
   covered by the invariant and causality sweeps in
   `tests/unit/test_strategies.py`.
4. Bump `version` whenever the rules change, so stored signals stay traceable.
