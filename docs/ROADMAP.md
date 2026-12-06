# Development Roadmap

Each phase ends with: tests run and passing, errors fixed, functionality
verified, documentation updated, remaining work listed. A feature is listed
as done only when it is implemented **and** tested. Status values:
`done` · `in progress` · `not started` · `blocked (reason)`.

| Phase | Scope | Status |
|---|---|---|
| 1 | Core infrastructure, database, configuration, market data | done (see [report](#phase-1-report)) |
| 2 | Technical indicators and initial strategies | done (see [report](#phase-2-report)) |
| 3 | Backtesting and performance analytics | not started |
| 4 | Risk management and position sizing | not started |
| 5 | AI prediction and sentiment analysis | not started |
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

