# Development Roadmap

Each phase ends with: tests run and passing, errors fixed, functionality
verified, documentation updated, remaining work listed. A feature is listed
as done only when it is implemented **and** tested. Status values:
`done` · `in progress` · `not started` · `blocked (reason)`.

| Phase | Scope | Status |
|---|---|---|
| 1 | Core infrastructure, database, configuration, market data | done (see [report](#phase-1-report)) |
| 2 | Technical indicators and initial strategies | done (see [report](#phase-2-report)) |
| 3 | Backtesting and performance analytics | done (see [report](#phase-3-report)) |
| 4 | Risk management and position sizing | done (see [report](#phase-4-report)) |
| 5 | AI prediction and sentiment analysis | done (see [report](#phase-5-report)) |
| 6 | Paper trading and brokerage integration | not started |
| 7 | Web dashboard and notifications | not started |
| 8 | Optimization, security hardening, monitoring, deployment | not started |

Dependency order: 1 → 2 → 3 → 4 → (5 ∥ 6) → 7 → 8. Phase 4 (risk) must be
complete before any code path can submit an order, including paper orders.

---

## Phase 1 — Core infrastructure, database, configuration, market data

**Deliverables**
- Project skeleton, packaging, lint, CI, Docker image and compose stack.
- Validated configuration: environment settings (secrets as `SecretStr`) and
  `config/trading.yaml` (universe, provider routing, risk limits with hard
  bounds, schedule, paper-trading graduation criteria); live-trading gate.
- Structured JSON logging with secret redaction; injectable clock.
- NYSE trading calendar (holidays, observed rules, early closes, special
  closures, sessions, next/previous session, market-open checks).
- Redis cache and distributed locks with in-memory fallback; token-bucket
  rate limiter; circuit breaker.
- PostgreSQL schema + Alembic migration: instruments, universe memberships,
  price bars, news, earnings, financial statements, economic observations,
  ingestion runs, users, audit events.
- Provider abstraction and registry; providers for Alpaca, Polygon, Finnhub,
  Alpha Vantage, and local CSV files; shared HTTP client with retry,
  backoff, `Retry-After`, rate limits and redaction.
- Validation (OHLC integrity, sessions, future timestamps, duplicates,
  quotes), gap detection, staleness checks, latency classification.
- Ingestion service (idempotent, incremental, audited) for bars, news,
  earnings, financials, economic series, instrument metadata.
- FastAPI service: health/readiness, JWT auth + RBAC, system status, market
  clock/calendar, instruments, bars, latest quote, ingestion jobs and runs,
  data gaps, audit log. Operator CLI.

**Acceptance criteria**
- Migrations apply cleanly to an empty PostgreSQL database.
- Re-ingesting the same data inserts zero new rows.
- Invalid rows are rejected and recorded with a reason; valid rows stored.
- Calendar matches published NYSE schedules for 2024–2026.
- Live mode cannot be configured without the flag and confirmation phrase.
- No secret appears in logs, API responses or exception messages (tested).
- All tests pass against PostgreSQL and SQLite.

## Phase 2 — Technical indicators and strategies

**Deliverables**
- Indicator library: RSI, MACD, SMA/EMA, Bollinger Bands, VWAP, ATR, ADX,
  relative strength vs benchmark, volume analysis (relative volume, OBV),
  support/resistance (pivot clustering), trend identification, breakout
  detection.
- `Strategy` interface and `Signal` model (ticker, action, confidence
  labelled calibrated/uncalibrated, entry, stop, target, suggested size,
  risk/reward, indicator snapshot, reason, strategy version/params hash).
- Strategies: momentum, trend following, MA crossover, breakout, mean
  reversion, relative strength, volume-based.
- Point-in-time `MarketContext` that only exposes data with
  `available_at <= as_of`.
- `signals` table, API endpoints, CLI to generate signals for a date.

**Acceptance criteria**
- Each indicator matches hand-computed reference values.
- Causality test: appending future bars never changes past indicator values
  or past signals.
- Every signal has a stop-loss on the correct side of entry and a reason.

## Phase 3 — Backtesting and performance analytics

**Deliverables**
- Event-driven backtester sharing strategy code with live trading; next-bar
  execution; commission, spread and slippage models; stop/target handling
  including gaps; portfolio-level accounting.
- Metrics: total/annualized return, volatility, Sharpe, Sortino, max
  drawdown, win rate, profit factor, average win/loss, exposure, trade
  count; benchmark comparison (buy-and-hold, SPY).
- Walk-forward and out-of-sample evaluation with rejection rules; strategy
  comparison engine; results persisted; API and CLI.

**Acceptance criteria**
- Deterministic results on fixed inputs; known-answer tests (e.g. a
  constant-price series yields only cost-driven losses).
- No-look-ahead tests: a strategy that peeks at the future must be
  impossible to express through the context API.
- Results computed only on real stored data; no published figure without
  the data range, costs and assumptions attached.

## Phase 4 — Risk management and position sizing

**Deliverables**
- `RiskEngine` with every check listed in ARCHITECTURE §4.7, persisted
  per-check results, volatility-adjusted sizing, kill switch, automatic halt
  on daily-loss/drawdown breach with admin-only reset, duplicate-order
  protection, buying power, market hours, data freshness.
- Integrated into the backtester (so backtests respect the same limits).

**Acceptance criteria**
- Tests for each limit at, just below and just above the threshold.
- No code path from strategy/AI to broker that skips the risk engine
  (enforced by architecture tests on imports and call graph).

## Phase 5 — AI prediction and sentiment

**Deliverables**
- Feature store over point-in-time data; labels with purge/embargo.
- Models: direction probability, volatility, trend continuation/reversal,
  momentum strength; baselines first; calibrated probabilities.
- Walk-forward training/validation; model registry with versions,
  champion/challenger comparison, manual approval, rollback.
- News/earnings/filings sentiment (provider sentiment + local NLP),
  event detection, SEC EDGAR ingestion.

**Acceptance criteria**
- Leakage tests (shuffled-future and timestamp-shift tests).
- Calibration metrics reported; uncalibrated outputs labelled as such.
- A model is never promoted without validation and approval.

## Phase 6 — Paper trading and brokerage integration

**Deliverables**
- `Broker` abstraction; Alpaca adapter (paper/live URLs), simulated broker.
- Order manager: bracket orders, idempotent `client_order_id`, retries,
  reconciliation, broker-side position verification.
- Scheduled worker with leader lock: ingestion → signals → risk → orders →
  reconciliation → daily report.
- Live gate completion: admin authorization, paper track-record minimums,
  separate live credentials; no automatic promotion.

**Acceptance criteria**
- Paper-trading integration tests against mocked Alpaca and (with
  credentials) the Alpaca paper API.
- Crash/restart test: no duplicate orders after restart mid-cycle.

## Phase 7 — Dashboard and notifications

Next.js + TypeScript dashboard (main, AI analysis, trading activity,
strategy performance, risk, configuration), responsive; email notifications
for opportunities, executions, stops, targets, daily summary, risk
breaches, provider/broker failures, emergency shutdowns.

## Phase 8 — Optimization, security, monitoring, deployment

Login rate limiting, encrypted DB secrets, backup/restore scripts and
tests, metrics and error monitoring, load and failure testing, production
compose/Kubernetes manifests, runbooks.

---

## Phase 1 report

Completed 2026-12-06.

### Test results

| Run | Result |
|---|---|
| `pytest` on SQLite (`-W error::ResourceWarning`) | 175 passed, 3 skipped (the 3 need Redis) |
| `pytest` on PostgreSQL 16 + Redis 7 | 178 passed, no warnings |
| Line coverage (`backend/`) | 91% |
| `ruff check .`, `ruff format --check .` | clean |
| `alembic check` against PostgreSQL | no drift between models and migration |
| Migration upgrade → downgrade → upgrade | clean on PostgreSQL and SQLite |
| Docker image + compose stack | built and started; `migrate` applied the schema, `/ready` reported database and Redis ok, admin created through the CLI inside the container, login and `/api/v1/system/status` worked, startup audited with the config SHA-256, process runs as non-root (uid 999), no secret in container logs; ingestion without provider keys returned a clear 400 |

### Acceptance criteria

| Criterion | Evidence |
|---|---|
| Migrations apply cleanly to an empty PostgreSQL database | `migrated_db` fixture on PostgreSQL; compose `migrate` service; `alembic check` |
| Re-ingesting the same data inserts zero new rows | `test_reingestion_inserts_nothing`, `test_bar_upsert_is_idempotent` |
| Invalid rows rejected and recorded with a reason | `test_invalid_rows_rejected_and_reported`, `test_bad_ohlc_rejected`, other validation tests |
| Calendar matches published NYSE schedules 2024–2026 | `test_holidays_match_published_schedule`, `test_early_closes_match_published_schedule` (incl. 2025-01-09 national day of mourning) |
| Live mode impossible without flag and phrase | `test_live_mode_refused_without_flag`, `..._without_exact_phrase`, `test_cli_live_mode_refused` |
| No secret in logs, API responses or exception messages | `test_redact_*`, `test_json_formatter_redacts_*`, `test_errors_never_contain_secrets`, `test_validation_errors_never_contain_secret_values`, `test_system_status_shows_paper_mode_and_no_secrets` |
| All tests pass on PostgreSQL and SQLite | table above; CI runs both |

### Not verified / remaining work

- **Real provider APIs not exercised.** The build environment's network policy
  blocked `data.alpaca.markets`, `api.polygon.io`, `finnhub.io` and
  `www.alphavantage.co`, and no keys were available. Each client is tested
  against mocked responses in the provider's documented format only. Field
  names, pagination and plan entitlements must be confirmed with real keys
  using the steps in [DATA_PROVIDERS.md](DATA_PROVIDERS.md#verifying-a-provider).
  Until then, treat provider integrations as unverified.
- **No historical index-constituent source.** The universe is a static list of
  current large caps, so backtests over it carry survivorship bias. The schema
  supports dated memberships and delisted instruments; a data source is needed.
- **Alpha Vantage availability times are estimates** (no filing/release dates
  in the API); flagged `available_at_estimated` and conservative.
- **Quotes are not persisted.** Latest quotes are fetched, validated and cached
  for 5 s; storing snapshots for later analysis is not implemented.
- **No scheduler yet.** Ingestion runs from the CLI/API; the scheduled worker
  arrives in Phase 6.
- **Deferred to Phase 8:** login rate limiting per IP (account lockout exists),
  refresh tokens/revocation, encryption of secrets at rest beyond environment
  variables, TLS termination (compose binds to 127.0.0.1 only).

---

## Phase 2 report

Completed 2026-12-06. Details of the rules and conventions are in
[STRATEGIES.md](STRATEGIES.md).

**Built**
- Indicator library (`backend/strategies/indicators.py`): SMA, EMA, Wilder
  smoothing, RSI, MACD, rate of change, z-score, Bollinger Bands, true range,
  ATR, ADX/±DI, realized volatility, session VWAP and rolling VWAP, relative
  volume, OBV, relative strength vs benchmark, crossovers, trend direction,
  Donchian channels, breakouts, confirmed pivots, support/resistance.
- Point-in-time `MarketContext`: refuses any bar with `available_at > as_of`
  (`LookAheadError`).
- `Signal` model that validates itself (stop on the correct side, reason
  required, confidence in [0, 1] and labelled `uncalibrated`, no bar after the
  decision time), plus `Strategy` base class with data gates for missing,
  short or stale history.
- Seven strategies: momentum, trend following, MA crossover, breakout, mean
  reversion, relative strength, volume. Parameters are validated at startup;
  each signal records the strategy version and a SHA-256 of its parameters.
- `strategy_runs` and `signals` tables (migration 0002) with database CHECK
  constraints that mirror the signal rules; re-runs keep the first recorded
  signals.
- `SignalService` with a per-decision-time lock, per-strategy and per-symbol
  error isolation, and audit events (`signals.requested`, `signals.generated`,
  `signals.failed`).
- API: `/api/v1/strategies`, `/signals/generate` (trader), `/signals`,
  `/signals/{id}`, `/signals/runs`, `/indicators/{symbol}`, and a general
  `/api/v1/jobs/{id}` for polling any background job.
- CLI: `trading strategies`, `trading indicators`, `trading signals
  generate|list|runs`.

### Test results

| Run | Result |
|---|---|
| `pytest` on SQLite (`-W error::ResourceWarning`) | 298 passed, 3 skipped (the 3 need Redis) |
| `pytest` on PostgreSQL 16 + Redis 7 | 301 passed, no warnings |
| New Phase 2 tests | 121 (indicators 57, strategies/context/signal model 41, service integration 12, API 11) plus 2 CLI tests |
| Line coverage (`backend/`) | 92% overall; `backend/strategies/` 89–100% per module |
| `ruff check .`, `ruff format --check .` | clean |
| `alembic check` against PostgreSQL | no drift; upgrade → downgrade → upgrade clean on PostgreSQL and SQLite |
| Container smoke test (PostgreSQL + Redis, compose) | migrations to 0002 ran; with **synthetic** random-walk bars for the 21 configured symbols: `signals generate --date` stored 140 signals (14 BUY, 9 SELL, 117 HOLD); re-run inserted 0; an unclosed session was refused; API generate → job → list/filter/runs/indicators all worked; 24 actionable signals from the API all had a correct-side stop and a reason; audit events recorded; no secret, password or token in container logs; process uid 999 |

The container smoke test used the Phase 1 runtime image with the Phase 2 wheel
installed on top, because Docker Hub rate-limited (HTTP 429) the base-image
pull in this environment. Phase 2 changed neither the Dockerfile nor any
dependency; CI builds the image from the Dockerfile on every pull request.

### Acceptance criteria

| Criterion | Evidence |
|---|---|
| Each indicator matches hand-computed reference values | `TestReferenceValues` (27 tests: exact hand-computed values, fractions in comments, including edge cases such as flat windows, no movement, warm-up and gaps); cross-checks against independent loop implementations: `test_ema_matches_loop`, `test_rsi_matches_loop`, `test_atr_and_adx_match_loop`, `test_bollinger_matches_numpy` |
| Appending future bars never changes past indicator values | `test_appending_future_rows_never_changes_past_values` (every daily indicator, 23 cases), `test_session_vwap_is_causal` (intraday), `test_support_resistance_is_causal`, `test_pivots_are_reported_when_confirmed`. Mutation checks: making SMA look one bar ahead, or session VWAP use whole-session totals, makes the causality tests fail |
| Appending future bars never changes past signals | Strategies receive data only through `MarketContext`, which holds no bar available after the decision time, so a strategy cannot read a later bar. Tested at each layer: `TestContext.test_rejects_rows_not_yet_available` and `test_from_history_slices_by_availability` (the context), `test_future_bars_never_change_past_signals` (all 7 strategies, 8 synthetic paths, 3 decision times, 100 extra bars), and `test_session_date_only_uses_bars_available_at_that_close` (loading from the database). Mutation check: letting the context include the next bar makes the signal test fail. A look-ahead inside indicator code is caught by the indicator causality test above, not by the signal test, because the context removes future bars before any indicator runs |
| Every signal has a stop on the correct side and a reason | Enforced three times: the `Signal` constructor (`TestSignal.test_stop_must_be_on_the_correct_side`, `test_other_invariants`), the sweep `test_every_signal_satisfies_invariants` (7 strategies × 8 paths × 30 decision dates, also checks size and risk at the stop), and database CHECK constraints (`test_database_rejects_invalid_signals` on SQLite and PostgreSQL) |

### Not verified / remaining work

- **No strategy has been evaluated for returns.** All tests use synthetic
  price paths and check correctness only. Whether any rule has an edge after
  costs is unknown until Phase 3 walk-forward backtests, and the defaults may
  well have none.
- **Never run on real market data here.** The provider APIs are still
  unverified (Phase 1 report): the network blocked them and no keys were
  available. Signals over real data need a verified provider first.
- **Confidence is a heuristic**, stored as `uncalibrated`; it is not a
  probability of profit. Calibration arrives only with Phase 5 models.
- **Relative strength carries survivorship bias** because the universe is a
  static list of current large caps.
- **Daily bars only.** Every strategy supports `1d`; session VWAP exists as an
  indicator but no intraday strategy is implemented.
- **Entry is the last close**, a reference price. Gaps, slippage and fills are
  modelled in Phase 3 (backtests) and Phase 6 (paper trading).
- **SELL is not yet position-aware.** It means "bearish"; whether it closes a
  long or is ignored depends on portfolio state, which arrives with the risk
  engine (Phase 4) and paper trading (Phase 6). Shorting stays disabled.
- **No scheduler.** Signals are generated from the CLI/API; the scheduled
  after-close run arrives with the worker in Phase 6.

## Phase 3 report

Completed 2026-12-06. Rules, formulas and limitations are in
[BACKTESTING.md](BACKTESTING.md).

**Built**
- Shared signal path: `Strategy.lookback_bars` (`required_bars` + 250
  warm-up bars) is the exact window used by both `SignalService` and the
  backtester. `PointInTimeHistory` hands out `MarketContext` objects that
  contain only bars available at each decision time. Indicator internals
  (ADX, RSI, Bollinger, trend direction, recursive smoothing) were rewritten
  in NumPy for speed. Outputs were checked identical to the previous
  implementation on 3,600 comparisons before the old code was removed.
- Signal streams, computed once per strategy and parameter set and
  optionally in parallel processes with identical results
  (`backtest.signal_workers`).
- Engine (`backend/backtesting/engine.py`): next-open fills; stop/target
  handling within the bar, with gap fills; entry cancellation on gaps beyond
  the levels or missing bars; exits when data ends; final liquidation;
  portfolio accounting with whole shares and cash that can never go negative;
  interim position rules taken from the `risk:` config plus an ADV
  participation cap; counters for every skipped, reduced or ignored order.
- Cost model: half-spread, slippage, square-root market impact on ADV, and
  per-share/percentage commission with a minimum.
- Metrics (total return, CAGR, volatility, Sharpe, Sortino, max drawdown and
  its length, win rate, profit factor, average win/loss, expectancy, exposure,
  trade count, costs) and benchmarks (SPY and an equal-weight universe, both
  buy-and-hold with the same costs; excess return, beta and correlation versus
  SPY).
- Walk-forward: rolling train/test windows, grid selection on training windows
  only, a chained out-of-sample curve, rejection rules, a trial count and a
  grid-size cap.
- Strategy comparison over shared data, dates, capital and costs (`group_id`).
- Provenance report: data range, bar counts per provider, a SHA-256
  fingerprint of every bar used, a synthetic-data flag and a plain-language
  assumptions list, stored with every result and returned with every figure.
- Persistence: `backtests` and `backtest_trades` tables (migration 0003) with
  CHECK constraints; `BacktestService` with validation before queueing and
  audit events (`backtest.requested`, `backtest.completed`,
  `backtest.failed`).
- API: `POST /api/v1/backtests`, `/backtests/walk-forward`,
  `/backtests/compare` (trader, background jobs); `GET /api/v1/backtests`,
  `/backtests/{id}`, `/backtests/{id}/trades`, `/backtests/{id}/equity`
  (viewer).
- CLI: `trading backtest run|walk-forward|compare|list|show`.
- Config: an explicit `backtest:` section in `config/trading.yaml`. A test
  checks it equals the documented defaults, and out-of-range values or
  unknown keys stop the process.

### Test results

| Run | Result |
|---|---|
| `pytest` on SQLite (`-W error::ResourceWarning`) | 378 passed, 3 skipped (the 3 need Redis) |
| `pytest` on PostgreSQL 16 + Redis 7 | 381 passed |
| New Phase 3 tests | 80: engine, costs, metrics, benchmarks, walk-forward and look-ahead (40 unit); service against the database (18 integration); API (12); CLI (1); backtest config validation (9) |
| Line coverage (`backend/`) | 93% overall; `backend/backtesting/` 87–100% per module (`signals.py` 87%: code run inside worker processes is not measured) |
| `ruff check .`, `ruff format --check .` | clean |
| `alembic check` | no drift on PostgreSQL and SQLite; upgrade → downgrade → upgrade clean on both, including 0003 ↔ 0002 |
| Container smoke test | image built from `docker/Dockerfile` (with the proxy CA passed as a build secret); against PostgreSQL + Redis with **synthetic** random-walk bars for 5 symbols: migrations to 0003; API backtest job queued → finished; detail, trades and equity responses carried the data range, provider counts (`synthetic-test`), fingerprint, costs and assumptions, with the synthetic-data warning first; `trading backtest run` in the container printed the same and wrote the warning to stderr; no errors in the server log |

### Acceptance criteria

| Criterion | Evidence |
|---|---|
| Deterministic results on fixed inputs | `test_results_are_deterministic` (same equity, trades and statistics on two runs), `test_parallel_signal_generation_matches_in_process` (process pool gives the same result as in-process), `test_results_are_reproducible` (two stored runs in the database: identical metrics, equity curve, trades and data fingerprint) |
| Known-answer tests | `test_constant_price_loses_exactly_the_costs`: on a constant price every round trip loses exactly its costs (−$22.00, then −$21.80; final equity 100,000 − 43.80). Also `test_buy_and_hold_on_a_constant_price_loses_only_costs`, hand-computed cost tests (`TestCosts`), parametrized stop/target/gap fill prices (`test_stop_and_target_fills`), `test_return_metrics_known_values`, `test_trade_metrics_known_values`, `test_relative_metrics` |
| A peeking strategy cannot be expressed through the context API | Strategies receive only a `MarketContext`, which never holds a bar available after the decision time. `test_a_strategy_cannot_see_the_future_through_the_context`: a strategy that reads "tomorrow's" close made 0 trades and 0 errors over 260 sessions. `test_nothing_reachable_from_the_context_is_later_than_the_decision_time` searches every frame reachable from the context (over 1,000 checks). `test_a_leaking_history_is_refused_by_the_context`: if slicing handed over one bar too many, the context raises `LookAheadError`. Mutation check: making `PointInTimeHistory` hand out one future row made 4 tests fail, including the live-vs-backtest signal equality test |
| Next-bar execution | `test_orders_fill_at_the_next_open_never_at_the_signal_close`. Mutation check: filling entries at the signal session's close made this test fail |
| Same strategy code as live | `test_backtest_signals_equal_live_signals`: for 3 strategies and 2 dates, backtest signals equal what `SignalService` stores; `test_backtest_context_matches_live_context_construction` |
| Results computed only on stored data | The service loads bars only from `price_bars`; there is no other input path. `test_missing_data_fails_cleanly_and_is_recorded`: with no stored bars the run fails and is recorded as failed; `test_partially_missing_symbols_are_reported` |
| No figure without data range, costs and assumptions | Stored on every result (`test_backtest_is_stored_with_provenance_costs_and_assumptions`) and present in every API response that carries a figure (`_has_provenance` in `tests/api/test_backtests_api.py`: list, detail, trades, equity, compare) and every CLI output (`test_cli_backtests`). `trading backtest list` shows no figures. Synthetic data leads with a warning; `test_non_synthetic_provenance_has_no_synthetic_warning` covers the other case |
| Walk-forward rejection rules | `test_rejection_rules` (each rule alone), `test_walk_forward_end_to_end` (window selection, chaining of the out-of-sample curve), `test_walk_forward_is_stored_with_verdict_windows_and_trials` |

A review of the new endpoints found that an oversized parameter grid was
enumerated before the size cap was checked, so a single request could hang a
worker. The cap is now checked by counting first.
`test_huge_grid_is_refused_without_enumerating_it` refuses 10^18 combinations
in under a second; with the old ordering the test ran until it was killed.

### Not verified / remaining work

- **No backtest has been run on market data.** Every result in this phase came
  from synthetic random walks. Nothing here says whether any strategy is
  profitable, and the defaults may have no edge after costs. Running the
  walk-forward on real history requires a verified data provider (the provider
  APIs are still unverified: see the Phase 1 report).
- **Costs are uncalibrated estimates.** Compare them with paper-trading fills
  (Phase 6) before trusting any result.
- **Interim position rules only.** Daily-loss and drawdown halts, correlated
  exposure limits, order-count limits and the kill switch are not simulated.
  The Phase 4 risk engine must be wired into the backtester so that backtests
  and paper trading use the same risk code.
- **Long only.** Shorting is not simulated.
- **Daily bars only.** There is no intraday path within a bar, so the
  stop-first rule for bars that touch both levels is an assumption.
- **Survivorship bias.** The universe is a static list of current symbols until
  a historical-constituents source is connected. Every result says so.
- **The synthetic flag relies on provider labels.** A CSV import is trusted as
  labelled.
- **Walk-forward windows start flat** and are liquidated at their end, which
  adds costs that a continuous strategy would not pay. `trials` counts the
  configurations of one run, not all research done on the same data.
- **Benchmarks are invested one session longer** than the strategy can be.
- **No scheduler and no dashboard.** Backtests run from the CLI or API. Charts
  arrive with the Phase 7 dashboard.

## Phase 4 report

Completed 2026-12-06. Every check, the sizing rules, the controls and their
limitations are in [RISK_ENGINE.md](RISK_ENGINE.md).

**Built**
- `RiskEngine` (`backend/risk/engine.py`): a pure function of proposal,
  portfolio, market and controls with 21 named checks, each returning pass or
  fail, a message, the values observed and the limit. Volatility-adjusted
  sizing (`floor(equity × risk_pct / |price − stop|)`) capped by position
  size, gross exposure, correlated exposure (rolling daily-return
  correlation; unmeasurable counts as correlated), ADV participation and
  buying power with a cost buffer. Pending entries use up capacity; pending
  exits do not free it. Reduce-only orders are blocked only by the kill switch
  and their own validity, freshness, duplicate and market-hours checks.
- Sealed approvals (`backend/risk/approval.py`, HMAC with a per-process key,
  60-second default expiry) and the order gateway
  (`backend/execution/gateway.py`), the only code that calls a broker. It
  accepts only intact, unexpired, unused approvals. A broker interface exists
  (`backend/brokerages/base.py`); no adapter does yet.
- Architecture tests on the import graph and call sites (no path from
  strategy or AI code to a broker, the gateway, approval minting or the risk
  service; only the gateway calls `submit_order`; only the approval module
  builds approvals; the backtester sizes through the engine).
- Controls (`backend/risk/service.py`): kill switch (trader on; admin off with
  reason and confirmation), automatic daily-loss and drawdown halts from
  account snapshots (admin reset with reason and confirmation; a reset
  re-bases the references, never the limits), dry-run evaluations against
  stored bars, all audited.
- Persistence (migration 0004): `risk_state` (one row, seeded with both
  switches off), `account_snapshots`, `risk_decisions` (every check and the
  inputs, unique per mode and idempotency key), `backtests.risk_events`; CHECK
  constraints repeat the invariants.
- Backtester integration: every entry and exit goes through the engine; halts
  at session closes with a configured reset policy
  (`backtest.daily_loss_halt_reset`, `backtest.drawdown_halt_reset`); new
  `order_stats` names (`risk_rejected_<check>`, `risk_reduced_by_<check>`,
  `exit_rejected_<check>`, `halt_*`); the ADV settings moved from `backtest:`
  to `risk:` (`max_participation_of_adv`, `liquidity_lookback_days`).
- API: `GET /api/v1/risk/status`, `POST /risk/kill-switch/activate` (trader),
  `POST /risk/kill-switch/deactivate` and `POST /risk/halt/reset` (admin,
  `confirm: true`), `POST /risk/evaluate` (trader, dry run),
  `GET /risk/decisions[/{id}]`. No endpoint changes a limit.
- CLI: `trading risk status | kill-switch on|off | reset-halt | evaluate |
  decisions | decision`; turning trading back on asks the operator to type
  `RESUME TRADING` and has no bypass flag.

### Test results

| Run | Result |
|---|---|
| `pytest` on SQLite (`-W error::ResourceWarning`) | 537 passed, 3 skipped (the 3 need Redis) |
| `pytest` on PostgreSQL 16 + Redis 7 | 540 passed |
| New Phase 4 tests | 160: risk engine (86 unit, every limit at/below/above its threshold plus 400 random proposals); architecture and gateway (22); risk service against the database (29); API (10); CLI (1); backtester halts, limits and returns (7); risk config validation (5). Three Phase 3 backtest tests were updated for the new statistic names (and one for the new correlated-exposure limit) |
| Line coverage (`backend/`) | 94% overall; `risk/engine.py` 99%, `risk/models.py` 99%, `risk/approval.py` 98%, `risk/service.py` 97%, `execution/gateway.py` 100%, `repositories/risk.py` 95%, `routers/risk.py` 86% (some error branches), `backtesting/engine.py` 93% |
| `ruff check .`, `ruff format --check .` | clean |
| `alembic check` | no drift on PostgreSQL and SQLite; upgrade → downgrade → upgrade clean on both, including 0004 ↔ 0003 and down to base on PostgreSQL; upgrading a database with an existing Phase 3 backtest fills `risk_events` with `[]`; the migration seeds the control row with both switches off |
| Container smoke test | image built from `docker/Dockerfile`; against PostgreSQL + Redis with **synthetic** bars for 5 symbols (last bar 2024-07-10): migrations to 0004; a trader turned the kill switch on (a trader turning it off got 403; an admin without `confirm` got 422, with it 200); a dry run while it was on was rejected with `kill_switch` binding, 20 checks stored, and the price reported stale (604 sessions behind); `trading risk evaluate` and `trading risk status` in the container worked; every change was audited with the right actor; no errors in the server log |

### Acceptance criteria

| Criterion | Evidence |
|---|---|
| Tests for each limit at, just below and just above the threshold | Engine, parametrized per limit (`tests/unit/test_risk_engine.py`): `test_risk_per_trade` (requested 249/250/251 shares against a 250-share budget), `test_position_size`, `test_gross_exposure`, `test_gross_exposure_full`, `test_correlated_exposure`, `test_correlation_threshold` (0.69/0.70/0.71), `test_participation`, `test_buying_power`, `test_daily_loss`, `test_drawdown`, `test_open_positions`, `test_order_rate`, `test_liquidity`, `test_market_hours` (window edges ± 1 s), `test_stop_loss`; exact-budget rounding (`test_risk_per_trade_exact_budget_is_not_lost_to_rounding`). Persisted halts: `test_daily_loss_limit_halts_trading_at_the_threshold` (98,001 / 98,000 / 97,999 against 100,000 and a 2% limit) and `test_drawdown_limit_halts_across_sessions` (day 6 below, day 7 above 10%). Backtests: `test_daily_loss_halts_new_entries_but_not_exits`, `test_drawdown_halt_needs_a_reset` |
| Every check persisted with the decision | `test_clean_approval_records_every_check`; `test_dry_run_uses_only_bars_available_at_submission` (stored decision has all 20 opening checks in order, the inputs and the controls; read back identical) |
| No code path from strategy/AI to broker skips the risk engine | `tests/unit/test_architecture.py`: transitive import closure from every strategy (and future AI) module excludes execution, brokers, approval minting, the risk service and its repository; `submit_order` is called only by the gateway; `ApprovedOrder`/`_seal` are used only by the approval module; the gateway refuses rejected decisions, altered approvals (quantity, symbol, stop, expiry, seal), hand-built and foreign objects, expired, future and reused approvals |
| AI or strategies cannot override risk controls | Same tests; the risk config is frozen (`test_limits_cannot_be_changed_at_runtime`); no API route changes a limit (`test_no_endpoint_changes_limits`) |
| Kill switch; automatic halt; admin-only reset | `test_kill_switch_on_and_off_is_audited`, `test_kill_switch_and_halt_apply_to_dry_runs` (kill switch blocks exits too; halt blocks entries only), `test_a_halt_is_recorded_once_and_survives_recovery`, `test_admin_reset_rebases_references_not_limits`; API role and confirmation tests (`test_kill_switch_roles_and_confirmation`, `test_halt_reset`); CLI confirmation (`test_cli_risk_controls`) |
| Duplicate-order protection, buying power, market hours, data freshness | `test_duplicate_orders`, `test_idempotency_keys` (409 on reuse, database unique constraint), `test_buying_power`, `test_pending_entries_count_against_gross_exposure_and_buying_power`, `test_market_hours`, `test_no_session_blocks_everything`, `test_data_freshness`, `test_price_from_the_future_is_refused`, `test_stale_and_missing_data`, and point-in-time prices in dry runs (today's bar is not used before the close) |
| Integrated into the backtester | `test_the_backtester_sizes_orders_through_the_risk_engine` (architecture), `test_risk_limits_bind_in_backtests`, `test_position_limits_and_priority`, `test_gross_exposure_cap_reduces_size`; 400 random proposals never exceed any limit (`test_random_approvals_never_exceed_limits`) |

Mutation checks (each change made by hand, tests run, change reverted):
in the backtester, resetting every halt, never passing the halt to the engine,
not re-basing the peak, measuring daily loss from the initial capital and
blocking exits during a halt each made 1–4 tests fail; in the risk service,
reading bars without the point-in-time filter, re-triggering a halt while
halted, keeping the peak on reset, using the first snapshot of the session as
the daily reference, ignoring the reset reference, ignoring the stored
controls in dry runs and accepting future snapshots each made 1–7 tests fail.

Found and fixed during verification:
- The backtester computed a daily return across a missing bar (a two-session
  return), while the live service treats it as unknown. Both now treat it as
  unknown (`test_correlation_returns_skip_missing_bars`).
- In the container smoke test, a dry run on bars older than the look-back
  window answered "no stored daily bars" instead of reporting the latest bar
  as stale. It now loads the latest bar however old, and the decision says how
  many sessions behind it is (`test_old_data_is_reported_stale_not_missing`;
  the test fails without the fix).

Performance: on 10 synthetic symbols over 450 sessions, decisions including
every risk evaluation took 0.47 s of a 22.4 s profiled run; signal generation
takes almost all the time.

### Not verified / remaining work

- **No account snapshots are recorded in a running system yet.** The
  automatic halts trip from snapshots, which the Phase 6 broker integration
  records after each reconciliation. Until then halts are exercised by tests
  and backtests only, and the kill switch is the manual stop.
- **No broker adapter exists.** The gateway and the broker interface are in
  place, but nothing can reach a broker. Duplicate protection in the gateway
  is per process until Phase 6 stores submitted orders.
- **Dry-run prices are daily closes**, not live quotes (Phase 6).
- **Not implemented:** a sector-concentration limit, pattern-day-trader rules,
  wash-sale and short-sale-restriction handling. Shorting stays disabled.
- **Correlation clusters use a fixed 60-session window** of daily returns;
  correlations rise quickly in a crisis.
- **Backtest halts are evaluated at closes only**, and their resets follow a
  configured policy rather than a person's review.
- **One account per deployment:** the kill switch and halt are global.
- **No market data has been used.** As in earlier phases, every test uses
  synthetic prices; nothing here says anything about profitability.

---

## Phase 5 report

Completed 2026-12-06. Design, validation rules and limitations are in
[ML.md](ML.md). **Every model result below comes from synthetic data**; no
model has been trained on market data, and nothing here says any model would
be profitable.

**Built**
- Point-in-time feature store (`backend/ai/features.py`): versioned sets
  `tech-v1` (20 fixed-window technical features) and `tech-sent-v1` (+ decayed
  news sentiment and article count). Bars are cut at `as_of` before anything is
  computed; no recursive smoothing, so training and serving compute identical
  values from any history start.
- Labels (`labels.py`) for direction, volatility, trend continuation/reversal and
  risk-adjusted momentum, trading at the next open, each with its label-end time.
- Purged, embargoed walk-forward folds and a purged calibration holdout
  (`splits.py`); evaluation against a baseline fitted on the same window
  (`training.py`); baselines, logistic/ridge and scikit-learn histogram gradient
  boosting (`estimators.py`); Platt and bounded isotonic calibration, log loss,
  Brier, AUC, ECE, reliability tables, regression metrics and residual
  quantiles (`metrics.py`).
- A validation gate of eight named checks, including AUC plausibility as a
  leakage alarm and a refusal of synthetic training data (overridable only by
  `ai.validation.allow_synthetic_data`, `false` in the shipped config).
- Model registry (`service.py`, migration 0005: `ml_models`, `ml_model_events`,
  `ml_model_comparisons`): candidate → approved → production → retired;
  champion/challenger comparison on identical rows and folds; admin-only
  approval, promotion, retirement and rollback with reason and confirmation;
  database CHECK constraints and a partial unique index repeat the rules.
  Artifacts are pickled, signed (HMAC-SHA256, `MODEL_SIGNING_KEY`, required in
  production) and verified before loading; other scikit-learn versions are
  refused.
- Predictions with calibrated probability, labelled uncalibrated score, or value
  with an 80 % interval; staleness; feature values with descriptions;
  linear contributions or permutation importance; warnings and a disclaimer.
- Text analysis (`sentiment.py`, `events.py`, `text.py`): provider sentiment and
  a transparent finance lexicon (`lex-v1`, negation-aware, every score lists its
  words); point-in-time decayed symbol sentiment; rule-based event detection
  (`rules-v1`) over headlines, earnings records and SEC filings; filing-document
  scoring that stores only the score.
- SEC EDGAR client (`backend/data/providers/sec_edgar.py`): required
  User-Agent (validated name + e-mail), rate limit ≤ 10 req/s, ticker → CIK,
  recent filings, size-capped documents; acceptance times read as US/Eastern.
  `ingest filings` stores filing metadata point in time (migration 0005:
  `sec_filings`, `article_sentiments`, `detected_events`).
- API (`/api/v1/ai/...`, `/api/v1/ingestion/filings`) and CLI (`trading ai ...`,
  `trading ingest filings`); admin decisions in the CLI need a typed phrase
  (`APPROVE 12`, `PROMOTE 12`, `RETIRE 12`, `ROLLBACK direction-5d`) and have no
  bypass flag; prompts go to stderr so stdout stays JSON.
- Architecture tests: `backend.ai` reaches no risk module, strategies, backtest
  engine, API, broker or gateway; the data, database and core layers do not
  depend on it.

### Test results

| Run | Result |
|---|---|
| `pytest` on SQLite (`-W error::ResourceWarning`) | 657 passed, 3 skipped (the 3 need Redis) |
| `pytest` on PostgreSQL 16 + Redis 7 | 660 passed |
| New Phase 5 tests | 120: features, labels and splits (22 unit); training, calibration, validation and signed artifacts (20 unit); sentiment, events and EDGAR parsing/client (23 unit); training, registry, predictions and fit serialization against the database (16); text analysis and EDGAR ingestion against the database with mocked HTTP (8); API (7); CLI (1); configuration (20); architecture (2); logging (1) |
| Line coverage (`backend/`) | 94% overall; `ai/features.py` 99%, `ai/labels.py` 100%, `ai/splits.py` 98%, `ai/training.py` 98%, `ai/metrics.py` 98%, `ai/estimators.py` 99%, `ai/service.py` 97%, `ai/artifacts.py` 100%, `ai/sentiment.py` 99%, `ai/events.py` 98%, `ai/text.py` 99%, `data/providers/sec_edgar.py` 96%, `repositories/ml.py` 97%, `repositories/text.py` 95%, `routers/ai.py` 100%, `cli.py` 88% |
| `ruff check .`, `ruff format --check .` | clean |
| `alembic check` | no drift on PostgreSQL and SQLite; upgrade → downgrade to 0004 → upgrade clean on both, and base → head on PostgreSQL |
| Container smoke test | see below |

Container smoke test: image built from `docker/Dockerfile` (scikit-learn and
SciPy wheels included) and run with `ENVIRONMENT=production` against PostgreSQL
16 + Redis 7, with **synthetic** AR(1) bars (φ = −0.3, an injected effect) for 6
symbols over 700 sessions. Without `MODEL_SIGNING_KEY` the container refused to
start. With a config allowing synthetic data, the CLI trained a gradient-boosting
and a logistic direction-1d model (out-of-sample log-loss skill +0.036 and
+0.033 against the base rate, both passed validation); with the image's own
config a direction-5d model failed only the `real_data` check and its approval
was refused (CLI and API, 409). A wrong confirmation phrase changed nothing.
Promotion before a comparison was refused; after a won comparison against the
baseline model 1 was promoted; model 2 then beat it on identical rows (3,834
rows, 5 folds, improvement 0.77 %) and was promoted; a rollback restored
model 1 with the full event history. Predictions loaded the signed artifact in
fresh container processes (bar of the last completed session, `stale: false`;
`stale: true` when asked "now"). Over HTTP: role checks (403), naive timestamps
(422), missing `confirm` (422), volatility, momentum and uncalibrated direction
models trained as jobs (the last labelled "UNCALIBRATED score: not a
probability"), sentiment and event endpoints on an empty news table, filing
ingestion without a User-Agent (503 with instructions) and with one but EDGAR
unreachable from the sandbox (a recorded failed run with a `provider_error`
issue). No errors in the server log; every action audited with its actor.

Found and fixed during verification:
- **Training jobs at INFO log level failed after storing the model**: a log call
  passed `name` in `extra`, which `logging` reserves. Tests log at WARNING, so
  only the container smoke test (INFO) caught it. Fixed, and a static test now
  checks every `extra=` dict in `backend/` against the reserved attributes (it
  fails without the fix).
- Filings stored with a Python `None` sentiment became JSON `null`, so "unscored"
  filings were never found; the column is now left out on insert (SQL `NULL`).
- Isotonic calibration on small holdouts produced 0/1 probabilities and
  negative skill; outputs are bounded to 0.01–0.99 and `auto` uses Platt scaling
  below 1,000 holdout rows.
- The CLI asked for the typed approval phrase before telling the operator that
  the model had failed validation; it now refuses first.
- **Concurrent fits oversubscribed the CPU**: running the SQLite and PostgreSQL
  suites side by side stalled for over 10 minutes in a gradient-boosting test.
  Two concurrent fits on 4 cores went from 6 s to more than 120 s (with 2
  OpenMP threads each: 6.4 s). Trainings and comparisons are now serialized
  within a process (`test_fits_run_one_at_a_time_per_process` fails without the
  lock), and SETUP.md tells operators to set `OMP_NUM_THREADS` when several
  processes train.

Not rebuilt after the last fix: Docker Hub rate-limited (HTTP 429) every
rebuild of the image after the first. The changed modules (`ai/service.py`, `cli.py`)
were mounted over the installed ones in the built image for the API part of the
smoke test (before the fit lock was added); CI rebuilds the image on push.

### Acceptance criteria

| Criterion | Evidence |
|---|---|
| Leakage tests: shuffled future | `test_shuffled_future_does_not_change_features` (permuting every bar after *t* leaves features at or before *t* unchanged, several *t*), `test_sentiment_feature_shuffled_future`, `test_features_do_not_depend_on_where_history_starts`, `test_label_uses_only_its_own_window`, `test_shuffled_labels_destroy_the_effect` (skill < 0.005, AUC < 0.53, validation fails) |
| Leakage tests: timestamp shift | `test_timestamp_shift_hides_bars_until_available` (a bar whose `available_at` moves past the decision time is not used), `test_sentiment_features_respect_availability_and_decay`, `test_symbol_sentiment_is_point_in_time`, `test_timestamp_shifted_features_are_flagged_as_leakage` (features shifted one bar: AUC > 0.9 and the `plausibility` check fails) |
| Labels with purge/embargo | `test_folds_are_purged_and_embargoed` (several horizons and embargoes: no training label reaches `test_start − embargo`), `test_label_ends_between_sessions_are_purged_conservatively`, `test_calibration_holdout_is_later_and_purged`, `test_direction_labels_trade_at_the_next_open` |
| Baselines first | every evaluation reports skill against a baseline fitted on the same window; baselines cannot be approved (`test_baselines_are_not_candidates`); on random walks no model shows skill (`test_no_skill_on_a_random_walk`) |
| Calibration metrics reported | log loss, Brier, AUC, ECE and reliability tables per fold and pooled (`test_metrics_match_reference_implementations` against scikit-learn, `test_calibration_repairs_distorted_probabilities`, `test_final_model_predicts_calibrated_probabilities`, `test_training_stores_a_validated_candidate`) |
| Uncalibrated outputs labelled | `test_uncalibrated_models_are_labelled_and_not_eligible` and `test_candidate_and_uncalibrated_predictions_are_labelled` (output "UNCALIBRATED score: not a probability", returned as `score`, never `probability`; validation fails) |
| Never promoted without validation and approval | service: `test_full_promotion_workflow`, `test_no_skill_cannot_be_approved`, `test_default_validation_refuses_synthetic_data`, `test_a_worse_or_equal_challenger_is_not_promoted`, `test_comparisons_must_be_newer_than_the_champion`; database: `test_database_refuses_unvalidated_or_duplicate_production` (CHECK constraints and the one-production index reject direct writes); API: `test_model_workflow_over_http`, `test_default_config_refuses_to_approve_synthetic_models`; CLI: `test_cli_ai` |
| Model registry: versions, champion/challenger, manual approval, rollback | `test_full_promotion_workflow` (versions per family, comparison on identical folds, rollback restores the replaced champion, events and audit); `test_tampered_or_foreign_artifacts_are_never_loaded`, `test_artifacts_are_loaded_only_when_signed_intact_and_compatible` (wrong key, altered bytes, wrong checksum, foreign object, other scikit-learn version) |
| Sentiment, event detection, EDGAR ingestion | `tests/unit/test_ai_text.py` (lexicon, negation, provider scores, decay, headline rules, earnings surprises and availability, 8-K items, EDGAR parsing, client User-Agent, rate limit and errors), `tests/integration/test_ai_text.py` (scoring once, point-in-time sentiment, filing ingestion and scoring with mocked HTTP, event detection from every source, a model with sentiment features) |
| AI cannot override risk controls | `test_ai_code_cannot_reach_risk_controls_strategies_or_the_api`, `test_strategy_code_cannot_reach_a_broker_or_the_risk_controls`; no AI endpoint or command touches a limit |

### Not verified / remaining work

- **No market data has been used.** Every model result is on synthetic series.
  On real daily data most specifications should be expected to fail validation.
- **SEC EDGAR has not been reached live** (blocked by this environment's
  network policy); the client follows EDGAR's documented formats and was tested
  against mocked responses. Verify with `trading ingest filings --symbols AAPL`
  and compare with sec.gov. Provider sentiment fields likewise come from the
  providers' documented formats (Phase 1 status).
- **Model outputs are not consumed by any strategy yet.** Wiring a production
  model in as a feature or filter (still behind the risk engine) is future work.
- **No live drift monitoring** of production models; only the stale flag.
- **Local NLP is a lexicon**, not a language model; no transformer is bundled.
  Headline event rules are keyword matches and will mislabel some stories.
- **Earnings availability is estimated** from the time-of-day code; filings
  older than EDGAR's recent-filings list (about 1,000 per company) are not read.
- **Training runs inside the API process** (background job thread, one fit at a
  time); a separate worker arrives with Phase 6. Several processes training at
  once must split the cores with `OMP_NUM_THREADS`. Large universes (up to 500
  symbols × years) are memory-bound in one process.
- **Deviations from the plan:** scikit-learn histogram gradient boosting instead
  of XGBoost; no PyTorch sequence model (optional in the plan); model artifacts
  live in PostgreSQL rather than a `models/` directory.

## Phase 6 report

**Delivered** (details: [EXECUTION.md](EXECUTION.md))

- `Broker` protocol; `AlpacaBroker` (paper/live URLs, retries on reads only,
  circuit breaker, lookup-before-resend on submissions, duplicate-id handling,
  stops rounded toward the entry); `SimulatedBroker` (brackets, OCO legs, cash
  account, faults for crash tests, a lock-protected state file shareable by the
  API and the worker).
- Write-ahead order journal, trades ledger, reconciliations, worker runs, daily
  reports and live authorizations (migration 0006).
- Trading service: reconcile → signals → risk engine → bracket orders →
  reconcile, with broker-clock, account-status, no-margin, PDT and
  discrepancy guards; exits cancel and confirm legs before selling.
- Reconciliation: order/leg states, trade opening and closing (no invented
  P&L), discrepancies, broker account snapshots feeding the automatic halts.
- Worker with a Redis leader lock: cycles per slot, reconciliations,
  ingestion and the daily report, each recorded and not repeated.
- Live gate: settings gate + separate live keys + admin authorization bound to
  the trading-config hash, granted only with paper minimums; nothing changes
  the mode automatically (architecture test).
- API (`/api/v1/trading`), CLI (`trading worker|trade|live`), Docker worker
  service (profile `trading`), docs.

**Acceptance criteria**

- Paper-trading integration tests against mocked Alpaca: **met** (adapter tests
  with mocked HTTP; end-to-end cycle tests against the simulated broker).
  Against the real Alpaca paper API: **not run** — this environment's network
  policy blocks Alpaca; needs your paper keys.
- Crash/restart: **met** — tests crash the process before the broker call,
  after the broker accepted the order, and with a lost reply; a second process
  and a rerun of the slot send nothing twice.

**Found and fixed during the phase**

- An unexpected exception during one submission aborted the whole cycle; it now
  marks that order unknown (settled by reconciliation) and the cycle continues.
- A leader whose lock expired unnoticed could never become leader again.
- A weekend reconciliation counted the previous Friday as a paper trading day
  for the live gate; only snapshots taken during a session's regular hours count.
- The API and the worker sharing one simulated-broker file would have
  overwritten each other's orders.
- Reconciliation discrepancies did not stop new entries; now a pre-trade
  discrepancy blocks new entries in that symbol (all symbols for an
  account-level one).

**Not verified / remaining**

- The Alpaca adapter against the real paper API (needs keys and network).
- Docker: the image builds the worker entrypoint, but no container run of the
  worker against a mock broker was done in this phase.
- Limit entries, shorting, fractional shares, order replace: not implemented.
- Notifications for discrepancies, halts and fills: delivered in Phase 7.
- No paper trading has been run on market data; there is no track record.

## Phase 7 report

**Delivered** (details: [DASHBOARD.md](DASHBOARD.md))

- Notifications: event sink wired into the risk service (kill switch, halts),
  reconciliation (fills, stops, targets, discrepancies, broker failures), the
  trading cycle (opportunities), the worker (job and ingestion failures, daily
  summary) and the live gate (authorize/revoke). Every event is stored with its
  delivery outcome (migration 0007); routing by kind and severity,
  de-duplication window, hourly cap that spares critical messages, circuit
  breaker, secret redaction. SMTP e-mail channel (STARTTLS/SSL, validated
  settings). API (`/api/v1/notifications`), CLI (`trading notify`).
- Dashboard: Next.js + TypeScript, six pages (overview, AI analysis, trading
  activity, strategy performance, risk, configuration), responsive, light and
  dark. Equity chart with hover tooltip and a table view. Controls limited to
  what the API allows each role (kill switch on; admin off / halt reset with a
  typed confirmation; test notification). New read-only endpoints
  `/trading/performance` and `/trading/equity`.
- Frontend Docker image (non-root, standalone output), compose `frontend`
  service on `127.0.0.1:3000`, CI job (typecheck, unit tests, build) and image
  build.

**Acceptance criteria**

- Dashboard with the six views, responsive: **met** — built with `next build`,
  driven in Chromium (Playwright) against a running API with the simulated
  broker: sign-in, every page in light and dark mode with no console errors,
  kill switch on and off through the UI (wrong phrase refused), chart tooltip,
  no horizontal overflow at 390 px width.
- E-mail notifications for opportunities, executions, stops, targets, daily
  summary, risk breaches, provider/broker failures and emergency shutdowns:
  **met in tests** against a fake SMTP client and the simulated broker; **not
  verified** against a real mail server (outbound SMTP is blocked here).

**Found and fixed during the phase**

- A Redis `dump.rdb` had been committed in Phase 6 (the server was started in
  the repository); removed and ignored.
- The equity chart scaled its text with its width and repeated axis labels
  ("$101k" twice) on narrow ranges; it now draws at pixel size with labels
  precise enough for the tick step.
- White text on the dark-mode red and blue buttons had low contrast.

**Not verified / remaining**

- Real SMTP delivery (run `trading notify test` with your server).
- No paper trading on market data has been run, so the dashboard has only been
  seen with a simulated account with no trades; figures with real activity
  (long tables, many points) were checked only in unit tests.
- No end-to-end browser tests run in CI (the Playwright check was manual);
  dashboard unit tests cover formatting, the API client and the chart.
- The CSP allows inline scripts (Next.js without nonces); tightening is
  Phase 8 work, with TLS, login rate limiting and monitoring.
- One delivery channel (e-mail); no SMS/chat integrations.

## Phase 8 report

**Delivered** (details: [RUNBOOKS.md](RUNBOOKS.md), [ARCHITECTURE.md §4.11](ARCHITECTURE.md))

- Login throttling per client address and per username (Redis counters, 429 +
  `Retry-After`, checked before the password), in front of the existing account
  lock.
- Prometheus metrics behind a bearer token: HTTP counts and latency by route
  template, and trading-state gauges read from the database at scrape time;
  12 alert rules (API/database/Redis down, kill switch, halt, discrepancies,
  failing reconciliation, stalled worker, unsettled orders, notification
  failures, error rate, live setting on). Optional Sentry with redaction.
- Backup and restore scripts: checksummed manifest, optional gpg AES-256
  encryption, retention; restore verifies before changing anything and runs in
  one transaction.
- Dashboard CSP with per-request nonces (no `'unsafe-inline'` scripts).
- Production compose overlay: Caddy TLS/HSTS as the only published service,
  hardened containers (read-only, no capabilities, no-new-privileges, limits),
  Prometheus, Alertmanager, scheduled backups. Runbooks for deployment,
  upgrades, backups/restore and each alert.
- Read-only load-test script; failure tests with real clients pointed at dead
  Redis and PostgreSQL endpoints.

**Acceptance criteria**

- Login rate limiting: **met** (API tests: per-user and per-address limits,
  reset on success, fail-open when Redis is down; checked by hand through the
  dashboard proxy that two client addresses get separate limits).
- Encrypted DB secrets: **not applicable as written** — the database stores no
  secrets (Argon2id password hashes, signed model artifacts); secrets come only
  from the environment or mounted files. Backups, which contain the whole
  database, can be encrypted.
- Backup/restore scripts and tests: **met** on PostgreSQL 16: plain and
  encrypted round trips give identical row counts and migration version; a
  wrong passphrase, a tampered archive and an unconfirmed restore change
  nothing.
- Metrics and error monitoring: **met** in tests (`/metrics` content and
  auth, failing probes, Sentry event scrubbing); Prometheus config and rules
  pass `promtool`. Sentry delivery to a real project: **not verified**.
- Load and failure testing: **partly met**. Load: 8 concurrent clients for
  20 s against the API on a 4-CPU development container with SQLite and a
  simulated account with no trades: 158 req/s, 0 errors, p95 between 50 and
  132 ms per endpoint. That says nothing about production hardware,
  PostgreSQL or real data volumes. Failure tests cover Redis and database
  outages, SMTP failures and the kill switch during outages.
- Production compose/Kubernetes: **compose met, Kubernetes not provided**. The
  overlay passes `docker compose config`; the backend and dashboard images were
  run read-only with all capabilities dropped and served requests. The full
  production stack (Caddy certificate issuance, Alertmanager, backup container)
  was **not started** here: Docker Hub rate-limited image pulls during the
  phase, and no public DNS name or mail server is available.

**Found and fixed during the phase**

- Behind the dashboard proxy every login would have shared one client address
  (the proxy's); verified that the forwarded client address reaches the API.
- `sha256sum` failed on unmatched globs in the backup manifest when optional
  files were absent.
- CI: the runner's newer `pg_dump` wrote `SET transaction_timeout`, which the
  PostgreSQL 16 server rejected on restore. `restore.sh` now refuses such an
  archive up front with the reason, and CI uses the version-16 client tools.

**Not verified / remaining**

- The production stack end to end (TLS issuance, Alertmanager e-mail, the
  backup container image build, which depends on the Debian `gnupg` package).
- Sentry delivery; real SMTP delivery (Phase 7).
- Kubernetes manifests; multi-host or high-availability PostgreSQL; off-host
  backup copies (documented as an operator step).
- No MFA; JWTs cannot be revoked individually.
- Performance optimization beyond measuring: no profiling-driven changes were
  made, as the measured latencies gave no reason for them at this scale.
- Everything carried over from earlier phases: no paper trading on market data,
  no provider or broker verified against the real APIs from this environment.
