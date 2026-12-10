# Technical Architecture

AI-assisted stock trading system: market data ingestion, quantitative and ML
analysis, strategy signals, an independent risk engine, backtesting, paper
trading and (explicitly gated) live execution.

> **No performance is promised.** Nothing in this system assumes any strategy
> will be profitable. Every model output is a probabilistic input that can be
> wrong, and the risk engine has the final say on every order.

---

## 1. Design principles

These are ordered. When two conflict, the higher one wins.

1. **Capital preservation over returns.** Risk controls are deterministic code,
   separate from strategy and AI code, and cannot be bypassed or reconfigured
   by them. A failure anywhere in the pipeline results in *no trade*, never a
   default trade.
2. **Correct data or no data.** All data is validated on ingestion, tagged
   with its provider and latency class (`historical`, `delayed`, `realtime`),
   and stored point-in-time (the moment it became *available*, not only the
   moment it describes). Stale or invalid data blocks trading.
3. **No look-ahead.** Every feature, prediction and backtest decision may use
   only information whose `available_at <= decision_time`. This is enforced in
   the data access layer, not left to each strategy.
4. **Explainability and auditability.** Every signal records the strategy,
   parameters, data snapshot and indicators that produced it; every order
   records which risk checks approved it. The audit log is append-only.
5. **Paper first; live is opt-in.** The default mode is paper. Live trading
   needs an explicit environment flag, a typed confirmation phrase, an admin
   authorization recorded in the audit log, and a paper track record that
   meets configured minimums. The system never promotes itself to live.
6. **Humans approve changes to rules.** Models may be retrained, but a new
   model is deployed only after validation and explicit approval. Risk
   parameters and trading rules are never modified by the system itself.
7. **Modularity.** Each component has a narrow interface (providers,
   strategies, models, brokers, notifiers) so it can be swapped or upgraded
   independently and tested in isolation.

## 2. System context

```
                ┌───────────────────────── External services ──────────────────────────┐
                │ Market data: Alpaca · Polygon · Finnhub · Alpha Vantage · CSV files   │
                │ Brokerage:   Alpaca (paper / live) · Interactive Brokers (future)     │
                │ Email (SMTP) · SEC EDGAR (Phase 5)                                    │
                └───────────────▲──────────────────────────────▲───────────────────────┘
                                │ HTTPS (rate-limited, retried) │
┌──────────────┐  HTTPS/JWT  ┌──┴──────────────────────────────┴──┐      ┌──────────────┐
│  Dashboard   │────────────▶│  API service (FastAPI)              │◀────▶│  PostgreSQL  │
│ (Next.js/TS) │             │  auth · RBAC · read models · admin  │      │  system of   │
└──────────────┘             └──────────────────┬─────────────────┘      │  record      │
                                                │                         └──────▲───────┘
                             ┌──────────────────▼─────────────────┐              │
                             │  Worker / scheduler                 │──────────────┘
                             │  ingestion · signals · risk ·       │      ┌──────────────┐
                             │  execution · reconciliation ·       │◀────▶│    Redis     │
                             │  reports · model evaluation         │      │ cache, locks │
                             └─────────────────────────────────────┘      └──────────────┘
```

Processes:

| Process | Responsibility | Scaling |
|---|---|---|
| `api` | REST API for the dashboard and operators; authentication; triggers jobs | stateless, N replicas |
| `worker` (Phase 6) | Scheduled pipeline: ingest → analyse → signal → risk → execute → reconcile → report | **single active instance** per account (Redis leader lock) so orders are never double-submitted |
| `postgres` | System of record: market data, signals, orders, fills, positions, audit | primary + backups |
| `redis` | Quote cache, distributed locks, job coordination, rate-limit state | ephemeral; loss is safe |
| `frontend` (Phase 7) | Dashboard | static/SSR |

Redis holds nothing that cannot be rebuilt. If Redis is unavailable the cache
degrades to a pass-through; locks fail closed (no job runs rather than two).

## 3. Code layout

```
backend/
  core/           config, enums, logging, clock, trading calendar, cache/locks,
                  rate limiting, circuit breaker, security (hashing, JWT), TOTP,
                  credential vault, errors
  database/       SQLAlchemy models, session management, repositories, Alembic migrations
  data/           domain models, provider abstraction + providers, validation,
                  data quality (gaps, staleness), ingestion and read services
  strategies/     (Phase 2) indicators, strategy interface, initial strategies
  backtesting/    (Phase 3) backtest engine, cost model, metrics, benchmarks,
                  walk-forward, provenance report, backtest service
  risk/           (Phase 4) pure risk engine and its value objects, sealed approvals,
                  risk service (kill switch, halts, account snapshots, dry runs)
  ai/             (Phase 5) features, labels, purged walk-forward training, calibration,
                  model registry, predictions, sentiment, event detection
  brokerages/     broker interface, Alpaca adapter, simulated broker, broker HTTP client
  execution/      order gateway (the only caller of submit_order), order journal,
                  trading service (cycles), reconciliation, worker, live gate,
                  exit policy, emergency procedure, daily/weekly/monthly reports,
                  paper validation, read-only records
  regime/         market regime engine (labels, tighten-only exposure rules)
  scanner/        eligibility screen, ranking, persisted scanner runs
  tenancy/        organizations, memberships, broker connections, org risk, usage
  notifications/  (Phase 7) notifier interface, email
  api/            FastAPI app, routers, dependencies, schemas
  cli.py          operator CLI (`trading ...`)
config/           trading.yaml: universe, providers, risk limits, schedule (no secrets)
docker/           Dockerfile, docker-compose.yml (+ .prod.yml), entrypoint
deploy/azure/containerapps/  Azure Container Apps app and job templates (not deployed)
config/environments/  staging and production settings templates (no secrets)
docs/             this document, roadmap, risks, setup, data providers
frontend/         (Phase 7) Next.js + TypeScript dashboard
tests/            unit/, integration/, api/ ... ; fixtures are synthetic and labelled as such
```

## 4. Component design

### 4.1 Configuration (`backend/core/config.py`)

Two layers, both validated at startup by Pydantic; invalid config stops the
process.

* **Environment settings** (`Settings`): deployment and secrets — database
  URL, Redis URL, JWT secret, provider API keys, SMTP, `TRADING_MODE`, the live
  trading flags. Secrets are `SecretStr`, never logged, never returned by the
  API, never committed (`.env` is git-ignored; `.env.example` documents them).
* **Trading configuration** (`config/trading.yaml` → `TradingConfig`):
  universe, benchmark, provider routing, data-quality thresholds, risk limits,
  schedule, paper-trading graduation criteria. Unknown keys are rejected
  (`extra="forbid"`) so a typo cannot silently fall back to a default. Limits
  have hard bounds (e.g. risk per trade ≤ 2%). The file's SHA-256 is recorded
  in the audit log at startup so any change to the rules is traceable.

Paper mode adds an allowlisted DB overlay (`backend/settings.py`, migration
0018), not a mutable YAML file. Saves use optimistic versions, actor/reason and
append-only rollback history. Credentials, broker/mode changes, execution gates,
strategy parameters and risk-control mutations are not editable here. A reviewed
eight-position installation ceiling is separate from the five-position default;
other maxima use the YAML defaults, all within `RiskConfig` hard bounds.
`PaperRuntime` atomically replaces an immutable service bundle at request/tick
boundaries, preserving broker/provider transports, vault and signing keys. Cycles retain their
config hash. In-flight work finishes on its captured bundle. Live mode neither
applies this overlay nor accepts its mutations.

Migration 0019 adds paper-run labels, resumable reset requests and run IDs on
financial/validation evidence. Reset holds the normal cycle lock, pauses entries,
cancels orders and obtains ordinary sealed approvals for closes. Only after a
clean flat account does one transaction archive the old run, start the next,
rebase paper risk references and persist the resumable stage. Final reconciliation
establishes the new baseline; resume is a separate operator action. Unfinished
requests block entries/resume across process reconstruction. No external
position gets a fabricated trade.

Current financial reads are run-scoped, not timestamp-partitioned. Positive
`paper_run_id` query parameters select an archived run on orders, trades,
performance, equity and report APIs. Daily reports have per-broker/per-run
uniqueness. Migration 0021 separates legacy namespace zero by explicit broker
provenance, including reports already in progress during a connection change.
Reports without verifiable broker provenance stay preserved and audited in an
unattributed namespace, outside connected accounts' report lists; no broker is
guessed. Shared market/model/settings evidence and operational logs remain
available. Before downgrading, back up/export these labels and histories:
the older schema cannot represent multiple reports for the same date, and
0019 and 0021 refuse lossy downgrades rather than delete evidence.

Migration 0022 adds the platform setup credential store. Values are encrypted
with the existing vault, bound to the credential name and version; plaintext
is excluded from representations and audit details and registered for log
redaction. Writes require paper mode, a persistent encryption key, a human
actor/reason and an atomic expected-version match. Clearing retains a versioned
tombstone so disconnect/reconnect cannot reuse a stale connection revision.
This store does not select an account, create a broker or grant order approval.
One database read binds credential values to their exact revisions. An outer
activation transaction can include the credential write and its audit event,
so a failed activation rolls both back. Paper runtime bundles resolve saved
broker, data-provider and e-mail values over immutable deployment defaults;
cleared credentials never restore those deployment values implicitly.
Broker revision changes rebuild transports and stale trading services are
fenced before reconciliation and submission. Paper cycle locks renew while
held and are checked before side effects; live execution keeps its existing
lock and authorization path.

Migration 0023 persists non-secret setup acknowledgements with an expected
version and audit trail. Missing or incomplete setup blocks entries and Resume,
not exits or broker protective stops. Acknowledgements alone never complete
setup or authorize trading. Synthetic test/replay bootstrap explicitly records
completed setup rather than adding a production bypass. An unconfigured paper
worker remains healthy while waiting for its saved connection and requires a
fresh reconciliation when the connection appears or changes. Read-only Alpaca
setup validation uses the fixed paper endpoint, rejects nonempty or blocked
accounts, and cannot submit or cancel orders.

Migration 0024 binds verified paper runs to a broker/account fingerprint;
legacy identity stays unknown rather than being inferred. Downgrade refuses
populated fingerprints instead of silently discarding attribution.
`execution/setup_connection.py` activates only a flat paper account with typed
human consent and a renewable operation lease. Old-account reconciliation,
new-account verification, credential revisions, run archival, an explicit
human-approved baseline and progress reset commit together. Ordinary
reconciliation rejects an unexpected verified account before recording its
equity. Lease ownership is context-local so an overlapping request cannot
borrow another request's lock after losing its own.
`execution/paper_flatten.py` is the one exception to "setup never trades": only
after the administrator types a separate confirmation, it cancels a *new* Alpaca
paper account's orders and closes its positions through the paper endpoint
(`AlpacaBroker.liquidate_paper_account`, the sole caller, refused for anything
but the paper URL). The approval is bound to a digest of the exact positions
and orders that were shown, requires an open market, refuses the account an
active paper run uses (use the paper reset flow, which keeps the journal
consistent), and is audited before and after. Architecture tests pin its single
caller and its lack of risk or gateway access.

Authenticated `/api/v1/setup` routes expose non-secret resumable progress and
admin-only paper mutations. `execution/setup_review.py` checks the real user,
password/MFA policy, current credential revisions and config hash, configured
bars/strategies, exact verified run and a fresh clean flat reconciliation.
Completion and human autopilot resume share a transaction; acknowledgements
cannot manufacture readiness. These new modules have broker/approval/control
architecture boundaries. `/setup` performs actual password, MFA/recovery,
paper-account, optional provider/e-mail and reviewed settings operations;
secret inputs and recovery codes remain in component memory, never browser
storage. The first unfinished step is reconstructed from persisted metadata.

**Live-trading gate (enforced at config load):** `TRADING_MODE=live` is
rejected unless `LIVE_TRADING_ENABLED=true` *and*
`LIVE_TRADING_CONFIRMATION` equals the exact phrase
`I UNDERSTAND LIVE TRADING USES REAL MONEY`. Phase 6 adds the remaining gates
(admin authorization in the audit log, paper track-record check, live broker
credentials distinct from paper ones).

### 4.2 Time and trading calendar (`backend/core/calendar.py`, `clock.py`)

* All timestamps are timezone-aware UTC in code and in the database
  (`UTCDateTime` column type enforces this even on SQLite).
* An injectable `Clock` (system clock in production, fixed/simulated clock in
  tests and backtests) is the only source of "now". No module calls
  `datetime.now()` directly; this is what lets backtests replay time without
  leaking the future.
* NYSE calendar implemented in-house (rule-based holidays, observed-date
  rules, early closes, documented special closures) with tests against
  published schedules. It answers: is this a session? open/close times (UTC)?
  next/previous session? expected bar timestamps for gap detection? It was
  built in-house to avoid a dependency that lags new pandas releases; the
  special-closure list must be maintained (documented in `RISKS.md`).

### 4.3 Market data layer (`backend/data/`)

```
 Provider (Alpaca/Polygon/Finnhub/AV/CSV)
     │  normalized domain objects (Bar, Quote, NewsItem, EarningsEvent,
     │  FinancialStatement, EconomicObservation, InstrumentInfo)
     ▼
 Validation  ──rejects──▶ data-quality issues (stored on the ingestion run)
     │ valid rows (+ warnings)
     ▼
 Repository upsert (idempotent, deduplicated on natural keys)
     ▼
 PostgreSQL ──▶ MarketDataService (point-in-time reads, as_of filters) ──▶ strategies/backtests/API
```

**Provider abstraction.** `MarketDataProvider` declares a set of
`Capability` values (`BARS`, `QUOTES`, `NEWS`, `EARNINGS`, `FINANCIALS`,
`ECONOMIC`, `INSTRUMENTS`). The `ProviderRegistry` builds only providers whose
credentials are configured and routes each capability to the provider named
in `trading.yaml` (e.g. bars from Alpaca, earnings from Finnhub, economic
series from Alpha Vantage). Switching provider is a config change; the
trading engine depends only on the domain objects.

**HTTP behaviour (shared `ProviderHTTPClient`).** Timeouts; token-bucket rate
limiting per provider; retries with exponential backoff and jitter on network
errors, 429 (honouring `Retry-After`) and 5xx; no retry on 4xx auth/request
errors; a circuit breaker that stops calling a provider after repeated
failures and reports it as unhealthy; API keys sent in headers where the
provider allows it and redacted from every log line and exception message
where it must go in the query string (Alpha Vantage).

**Latency classification.** Every bar and quote carries `feed_type`:
`historical` (a completed bar fetched after the fact), `delayed` (current-
session data with a known delay, e.g. Polygon status `DELAYED`, Alpaca SIP on
the free plan), or `realtime`. Each provider has a configured latency class;
the trading loop (Phase 6) refuses to act on `delayed` data unless explicitly
configured, and on anything older than `max_quote_age_seconds`.

**Validation (`validation.py`).** Rejects: non-finite or non-positive prices,
`high < max(open, close)`, `low > min(open, close)`, `high < low`, negative
volume, timestamps in the future, daily bars on non-sessions, intraday bars
outside the session (extended hours only if enabled), duplicates within a
batch, quotes with `bid > ask`. Warns (keeps the row, records the issue):
large single-bar moves (could be real), zero volume, wide spreads.

**Data quality (`quality.py`).** Gap detection against the trading calendar
(missing sessions for daily data; missing minutes for intraday, reported as
informational because thinly-traded minutes legitimately have no bar),
staleness checks for quotes and latest bars, and freshness reporting per
symbol.

**Point-in-time storage.** Bars become available at bar *end* (daily: session
close). News at `published_at`. Financial statements at the filing date when
the provider supplies it (Polygon), otherwise at `period_end + conservative
lag` with `available_at_estimated = true` (Alpha Vantage). Economic series
likewise. Every read API used by strategies takes `as_of` and filters on
`available_at`.

**Survivorship bias.** `instruments` keeps delisted securities
(`delisted_date`) and `universe_memberships` stores dated membership, so a
backtest universe is "what was in the universe on that date", not "what is in
it today". Populating historical membership requires a data source that
provides it (see `DATA_PROVIDERS.md`); until then backtests over a static
list carry an explicit survivorship-bias warning.

**Adjustments.** Bars are stored with an `adjustment` key (`raw`, `split`,
`all`). Signals and returns use `all` (split + dividend adjusted); order
prices for execution are always taken from live quotes, never from adjusted
history.

**Indexes and sectors.** Market indexes are tracked through liquid ETF proxies
(SPY, QQQ, IWM, DIA) because true index feeds need separate entitlements;
sector performance is computed from the SPDR sector ETFs. Both are ordinary
bars in the same pipeline, so they get the same validation.

### 4.4 Persistence (`backend/database/`)

PostgreSQL via SQLAlchemy 2 (synchronous ORM on psycopg 3) with Alembic
migrations. Synchronous access is deliberate: the workload is batch-oriented
and correctness of transactions matters more than concurrency; FastAPI runs
sync endpoints in its thread pool. Upserts use `INSERT … ON CONFLICT` on
natural keys, so re-running an ingestion is always safe.

Phase 1 tables:

| Table | Key / purpose |
|---|---|
| `instruments` | one row per security; `symbol` unique; listing/delisting dates; sector/industry |
| `universe_memberships` | (universe, instrument, start_date, end_date) — point-in-time universe |
| `price_bars` | PK (instrument, timeframe, adjustment, ts); OHLCV, vwap, trade count, provider, feed_type |
| `news_articles` | unique (provider, provider_id); headline, summary, url, symbols, published_at, provider sentiment |
| `earnings_events` | unique (instrument, fiscal period, provider); report date, time of day, estimates vs actuals |
| `financial_statements` | unique (instrument, period_end, fiscal_period, statement_type, provider); line items JSON; filed_at, available_at(+estimated) |
| `economic_observations` | unique (series_id, observation_date, provider); value, available_at(+estimated) |
| `ingestion_runs` | every ingestion: provider, dataset, parameters, counts (received/inserted/rejected), issues, status, duration |
| `users` | username, Argon2 password hash, role (`viewer` < `trader` < `admin`), active flag |
| `audit_events` | append-only: ts, actor, action, entity, details JSON |

Phase 2 added `strategy_runs` and `signals` (migration 0002). Phase 3 added
`backtests` (request, data provenance, costs, assumptions, metrics,
benchmarks, walk-forward windows and verdict, equity curve, statistics) and
`backtest_trades` (simulated round trips) in migration 0003, with CHECK
constraints on kind, status, verdict, date order, capital, quantities, prices
and long stop/target order. Later phases add `risk_decisions`, `orders`, `fills`, `positions`, `account_snapshots`,
`model_versions`, `predictions`, `notifications`, each via its own migration.

### 4.5 Strategy engine (Phase 2) — implemented

Details and per-strategy rules: [STRATEGIES.md](STRATEGIES.md).

* **Indicators** (`strategies/indicators.py`): pure, vectorized pandas
  functions (RSI, MACD, SMA/EMA, Bollinger, VWAP, ATR, ADX, relative strength,
  relative volume, OBV, pivots, support/resistance, trend, Donchian breakouts).
  Tested against hand-computed values, against loop implementations, and for
  causality (value at *t* unchanged when future rows are appended). Pivots are
  reported at confirmation time.
* **`MarketContext`** (`strategies/context.py`): the only data a strategy sees.
  It holds bars with `available_at <= as_of` and raises `LookAheadError` on any
  later row, whether built from the database (`SignalService`) or sliced from
  full histories (`from_history`, for Phase 3 backtests).
* **`Strategy` / `Signal`** (`strategies/base.py`): `run(context)` returns one
  `Signal` per symbol plus per-symbol errors (one failure does not stop the
  others). A `Signal` validates itself on construction: BUY needs
  stop < entry < target, SELL target < entry < stop, HOLD carries no prices,
  confidence in [0, 1] and labelled `uncalibrated`, a non-empty reason, and a
  bar no later than the decision time. Entries use ATR stops; reasons list
  every condition with its value.
* **Strategies** (`strategies/library/`): momentum, trend following, MA
  crossover, breakout, mean reversion, relative strength (cross-sectional),
  volume. Parameters come only from `config/trading.yaml`, are validated at
  startup and hashed (SHA-256 of name, version and parameters) into every
  signal.
* **`SignalService`** (`strategies/service.py`): resolves the decision time,
  loads point-in-time bars (+250 warm-up bars), runs the enabled strategies,
  stores signals idempotently under a `strategy_runs` record (config hash,
  strategy versions and parameters, counts, errors) and writes
  `signals.generated` / `signals.failed` audit events. Runs for the same
  decision time are serialized with a cache lock.
* **Database**: `strategy_runs` and `signals` (migration 0002). CHECK
  constraints repeat the signal invariants so no write path can store an
  invalid signal.
* Strategies propose; they cannot size final orders, submit orders or change
  risk limits. Indicative size (`suggested_position_pct`) uses the shared pure
  function in `core/sizing.py`; the risk engine makes the final sizing decision.

### 4.6 Backtesting (Phase 3) — implemented

Details, formulas and limitations: [BACKTESTING.md](BACKTESTING.md).

* **Shared code path.** Signals are produced by the same `Strategy.run` on the
  same `MarketContext` as live generation, with the same window
  (`lookback_bars` = `required_bars` + 250 warm-up bars). `PointInTimeHistory`
  (`strategies/context.py`) holds full histories and hands out contexts that
  contain only bars available at each decision time. A test checks backtest
  signals against `SignalService` output for the same dates.
* **Signal streams** (`backtesting/signals.py`) are computed once per strategy
  and parameter set over all decision times (session closes), optionally in
  parallel processes with identical results, then replayed by the simulation.
  This lets walk-forward reuse them across windows.
* **Engine** (`backtesting/engine.py`): daily sessions; orders decided at a
  close fill at the next open; stops and targets checked within each bar,
  with gap fills at the open for stops and no price improvement for targets;
  entries cancelled when the open is beyond the stop or target; whole shares;
  cash never negative; long only. Every entry and exit is evaluated by the
  Phase 4 risk engine with the configured limits, including daily-loss and
  drawdown halts (see §4.7).
* **Costs** (`backtesting/costs.py`): half-spread + slippage + square-root
  impact on ADV for market orders; commission
  `max(min, per share × qty + pct × notional)`. The defaults are estimates.
* **Metrics** (`metrics.py`), **benchmarks** (`benchmarks.py`: SPY and
  equal-weight buy-and-hold with the same costs) and **walk-forward**
  (`walkforward.py`: rolling train/test windows, grid selection on training
  windows, stitched out-of-sample curve, rejection rules, trial count).
* **Provenance** (`report.py`): data range, provider bar counts, a SHA-256
  fingerprint of every bar used, a synthetic-data flag and a plain-language
  assumptions list are stored with every result and returned with every
  figure.
* **Service** (`backtesting/service.py`): validates requests before queueing
  (completed sessions only, strategy parameter schema, grid cap), loads bars
  only from `price_bars`, persists results and trades, and writes
  `backtest.requested` / `backtest.completed` / `backtest.failed` audit
  events. API: `/api/v1/backtests…`; CLI: `trading backtest …`.
* Backtests never change the trading config, enable a strategy or loosen a
  risk limit; overrides and grids are stored with the result as research
  inputs.

### 4.7 Risk engine (Phase 4) — implemented

Details, every check and its limits: [RISK_ENGINE.md](RISK_ENGINE.md).

* **Engine** (`risk/engine.py`): a pure function of (proposal, portfolio
  state, market state, controls) → `RiskDecision(approved, approved_qty,
  binding_limit, checks[])`. Frozen inputs, no state, no I/O; it imports only
  config, enums, errors and sizing. Checks: kill switch, order validity,
  portfolio state, trading halt, daily loss, drawdown, market hours, data
  freshness, duplicate orders, daily order count, stop-loss present and on the
  correct side, short selling, liquidity, open positions, and the sizing
  limits (risk per trade, position size, gross exposure, correlated exposure,
  ADV participation, buying power). Volatility-adjusted sizing:
  `qty = floor(equity × risk_pct / |price − stop|)` capped by every other
  limit. Reduce-only orders are blocked only by the kill switch and their own
  validity checks.
* **Approvals** (`risk/approval.py`): an approved decision becomes an
  `ApprovedOrder` sealed with a per-process HMAC key and a short expiry.
* **Gateway** (`execution/gateway.py`): the only code that calls
  `Broker.submit_order`; accepts only intact, unexpired, unused approvals.
* **Controls** (`risk/service.py`): the kill switch (trader on, admin off) and
  automatic halts (an account snapshot reaching the daily-loss or drawdown
  limit; admin reset re-bases references, never limits) in the single-row
  `risk_state` table; account snapshots; dry-run evaluations against stored
  bars. Decisions are stored in `risk_decisions` with every check (migration
  0004) and audited.
* **Backtests** use the same engine; simulated halts reset per
  `backtest.*_halt_reset`.
* **Architecture tests** (`tests/unit/test_architecture.py`) check imports
  and call sites: strategy/AI code cannot reach the gateway, brokers, approval
  minting or the risk service; only the gateway calls `submit_order`; only the
  approval module builds approvals and only the risk service asks for one; only
  the execution package imports brokers or cancels orders; no code assigns the
  trading mode or the live switches; the backtester sizes through the engine.

### 4.8 AI layer (Phase 5) — implemented

Details, validation rules and limitations: `docs/ML.md`.

* **Features** (`ai/features.py`): versioned sets (`tech-v1`, `tech-sent-v1`)
  computed from bars cut at `as_of` before anything is computed; fixed windows
  only (no EMA/Wilder), so training and prediction compute identical values.
  Sentiment features use only articles available at the bar's `available_at`.
* **Labels** (`ai/labels.py`): direction, volatility, trend
  continuation/reversal and risk-adjusted momentum, trading at the next open;
  each label records when its window ends and when that was known.
* **Validation** (`ai/splits.py`, `ai/training.py`): purged walk-forward
  folds with an embargo; calibration on a purged held-out tail of each
  training window; every metric is out of sample and compared with a baseline
  fitted on the same window. A validation gate (skill vs baseline, fold
  consistency, calibration error, AUC plausibility as a leakage alarm, real
  data) decides whether a model *may* be approved.
* **Models** (`ai/estimators.py`): baselines (base rate; mean; volatility
  persistence), logistic/ridge, scikit-learn histogram gradient boosting
  (instead of the XGBoost originally planned; see ML.md §5). Classifier outputs
  are calibrated (Platt / bounded isotonic) or labelled "uncalibrated score"
  and refused approval.
* **Registry** (`ai/service.py`, tables `ml_models`, `ml_model_events`,
  `ml_model_comparisons`): `candidate` → `approved` (admin, passed checks only)
  → `production` (admin, won a champion/challenger comparison on identical
  rows and folds) → `retired`; rollback restores the replaced champion. Database
  constraints repeat the rules (approved/production only if validated; one
  production model per family). Artifacts are pickled, HMAC-signed with
  `MODEL_SIGNING_KEY` and verified before loading.
* **Optional paper lifecycle** (`execution/model_maintenance.py`): a weekly
  `model_maintenance` slot follows completed ingestion and reports. Migration
  0025 widens the job kind and retains evidence on downgrade. Stored bars must
  include the last completed session; each suite fit remains a challenger.
  Leader checks and progress marks separate fits/comparisons. Opt-in promotion
  locks the family, verifies its current champion/comparison, then checks real
  recognized provider provenance, signing, validation, matching fingerprint,
  purged sample/fold counts, strictly better ECE/Brier and monitoring/drift
  evidence in the same transaction as approval/replacement. Regression and
  CSV/unknown-source models require human review; no automatic first champion.
  New browser decisions/rollback are paper-only, with actor/reason audits and
  expected-champion rollback. Defaults are off and hot settings can only tighten
  the evidence margin. The orchestration's import closure cannot reach brokers,
  risk controls or execution authority.
* **Predictions** return a calibrated probability, a labelled score, or a value
  with an 80 % interval, plus staleness, feature values, an explanation,
  warnings and a disclaimer. Only production models are used by name.
* **Text** (`ai/sentiment.py`, `ai/events.py`, `ai/text.py`): provider
  sentiment plus a transparent finance lexicon (`lex-v1`, no transformer
  bundled); point-in-time decayed symbol sentiment; rule-based event detection
  over headlines, earnings records and SEC filings (`rules-v1`); SEC EDGAR
  filing ingestion (`data/providers/sec_edgar.py`) and filing-document scoring.
* **Boundaries**: `backend.ai` cannot reach any risk module, strategies, the
  backtest engine, the API, brokers or the gateway (architecture tests), and the
  data layer does not depend on it. Nothing is promoted, retrained or retuned
  automatically. Model outputs are not yet consumed by strategies; when they
  are, they enter as features or filters and orders still pass the risk engine.

### 4.9 Brokerage and execution (Phase 6) — implemented

Details: [EXECUTION.md](EXECUTION.md).

* `Broker` protocol (`brokerages/base.py`): account, positions, clock, orders
  by `client_order_id`, list, submit, cancel. `AlpacaBroker` (paper or live
  URL, chosen once from the settings) and `SimulatedBroker` (in-process paper
  account, optionally a lock-protected JSON file shared by processes).
* Write-ahead order journal (`orders`, migration 0006): a row is written before
  the broker call; deterministic `client_order_id` from mode, signal and
  decision time; risk decisions unique per key. Submissions are never retried
  blindly; unclear outcomes become `unknown` and reconciliation settles them.
* Bracket entries (broker-side stop and target, GTC); exits cancel the legs
  and confirm before selling.
* Reconciliation (`execution/reconcile.py`) updates orders and the `trades`
  ledger, records discrepancies and an account snapshot (which drives the
  automatic halts); a pre-trade discrepancy blocks new entries in that symbol.
* Worker (`execution/worker.py`) with a Redis leader lock runs cycles,
  reconciliations, ingestion and the daily report; jobs are recorded in
  `worker_runs` and not repeated for a completed slot. With
  `WORKER_HEALTH_PORT` set, `execution/worker_health.py` serves a liveness
  endpoint (`GET /health`, 503 when the loop stalls) for HTTP-probing
  platforms such as Azure Container Apps.
* Live gate (`execution/live_gate.py`): settings gate, separate live keys, and
  an admin authorization bound to the trading-config hash, granted only with
  the paper track-record minimums. Nothing changes the mode automatically.

#### Paper autopilot backbone

Migration 0014 adds the paper-only `autopilot_state` singleton. It records both
operator intent (`running`, `paused`, `stopped`) and effective state (also
`halted`), with actor, reason and timestamp. Initialization, pause/resume,
observed halt transitions and clean leader shutdowns have transactional audit
events. Risk halts are overlaid, never reset; a halt does not erase an operator's
pause. A clean shutdown records stopped without erasing intent, so restart
restores it. Crash detection remains a liveness concern, not inferred from a
stored running state.

`execution/autopilot.py` can read risk state but cannot reach brokers, the
gateway, live authorization or risk mutation/approval code (architecture tests).
The trading service checks pause before proposing each entry and again before
entry submission. Exits retain their normal sealed risk-approval path.
`execution/schedule.py` shares NYSE timing, job deduplication and retry rules
between the worker and the read-only schedule API, including holidays and early
closes. The market clock is the exchange calendar, not a new broker request.

`GET /api/v1/autopilot` is authenticated/read-only, including in live mode;
`POST /pause` and `/resume` require a trader and a reason and refuse non-paper
mode or an absent paper broker. Resume cannot clear a risk halt/kill switch.
Default Compose starts `paper-worker` with `--paper-only`, before any broker
is constructed for non-paper mode. The existing explicit worker command and
live gate are unchanged.

#### Paper self-healing

Migration 0015 persists a broker suspension separately from manual intent and
adds news, earnings and instrument worker-run kinds. Paper execution observes
broker failures, suspends entries transactionally, and releases only after
healthy broker clock reads and discrepancy-free reconciliation. Transitions
are audited and notified without erasing any manual/risk controls.

`execution/recovery.py` reuses gap reporting and bounded full-range ingestion
to repair interior gaps after daily ingestion. Residual gaps gate entries per
symbol. It has no broker or risk-control dependencies (architecture-tested).
News runs each cycle; earnings and instruments weekly. Missing optional
providers produce explicit partial records. All these mutation paths refuse
non-paper mode.

The risk service alone can clear a prior-session paper daily-loss halt after
clean pre-open and current reconciliations, at session open and only while
both loss limits are safe. Peak equity is retained; drawdown and kill-switch
controls cannot be cleared automatically. The paper Docker command runs a
separate progress watchdog that exits a stalled process for supervisor restart,
and optionally sends empty, bounded HTTPS heartbeat pings. Neither mechanism
retries an uncertain order submission.

`execution/performance.py` derives per-strategy, per-broker evidence from the
closed paper ledger using the same modeled round-trip costs as validation.
Migration 0016 persists disable-only paper strategy controls. Optional review
at each paper cycle audits its decision and can only disable entries after a
minimum sample; manual resume starts a new sample. Entry gating rechecks the
persisted control after sealed approval but before submission. No risk limits
or allocations change, and exits retain sealed approvals. Architecture tests
forbid this module from reaching brokers, the gateway or risk-control code.

### 4.10 Dashboard and notifications (Phase 7) — implemented

* Events (`core/events.py`): an `EventSink` protocol (`emit(kind, title, body,
  severity, details, dedup_key)`) that the risk service, reconciler, trading
  service, worker and live gate call; `NullSink` when none is given. Emitting
  never raises into the caller.
* Notifications (`notifications/`): `NotificationService` stores every event
  (`notifications` table, migration 0007) and routes it: disabled kinds and
  severities below the minimum are skipped, a de-duplication key sent within the
  window is suppressed, non-critical messages over the hourly cap are
  suppressed, the rest go to the selected e-mail/webhook channels (always the
  log). Each channel has an independent circuit; partial success preserves
  the failed-channel reason. Text and nested details are redacted before
  storage/delivery, and delivery decisions receive actor/reason audit events.
  Versioned per-event routes live in the reviewed hot settings overlay;
  webhook URL/auth/Pushover keys use the existing credential vault. Paper-only
  webhook sends pin a freshly checked public DNS address while retaining the
  original TLS hostname/Host. No redirects, ambient proxies, private or
  translated/local targets; bounded responses and credential-free errors.
  Native Slack/Discord/ntfy/Pushover payloads and generic JSON are supported. Details:
  [DASHBOARD.md](DASHBOARD.md#notifications).
* Paper digests (`execution/digest.py`): stored-only run-scoped entry/exit
  explanations, compact decision references, observed SPY intervals,
  conservative current-order risk, labeled mode-wide alerts and no-write
  next-session previews. Full checks/fills remain in the journal instead of
  being copied into every report. Previews never freeze a future watchlist.
  Historical protection is unknown rather than reconstructed from today's
  orders. Daily reports persist the digest; weekly/monthly views reuse it.
* Dashboard (`frontend/`): Next.js + TypeScript client of the API; the Next
  server forwards `/api/*` to the backend. It holds no logic the API does not
  enforce. Setup, reviewed paper settings/reset, pause/resume and risk controls
  retain API role, paper-mode, CSRF, audit and ceiling checks.
* Control center (`execution/overview.py`): a stored-only projection of the
  current explicit paper run/broker, with point-in-time SPY, stored peaks,
  conservative stop/pending-entry risk, session jobs/retries and explained
  fills. It reuses pure `risk.models.Holding`, never approval/control code.
  Architecture tests forbid broker/gateway/engine/service access and writes.
* Live updates (`execution/event_cursor.py`, `api/routers/events.py`): non-secret
  revision-only authenticated SSE invalidations over stored record changes.
  Connections are bounded to 55 seconds, re-authenticate each tick and reserve
  capped expiring process-local slots. No-transform/no-buffer headers preserve
  delivery through Next's proxy. The browser reconnects with backoff, restoring
  polling on failures; static editable forms do not subscribe to invalidations.
  These read paths cannot trade or modify controls, including in live mode.
* Operator evidence (`execution/operator_records.py`, `operator_health.py`,
  `api/routers/operator.py`): stored-only positions, explicitly run-scoped
  journal/decision chains, daily freshness, job failures and reconciliation
  clean rate. Working protection reuses the control center's conservative
  normalized-stop selector. New boundary tests forbid broker, gateway, risk
  service/control and database-write access in these projections.
* Shared worker diagnostics: the paper leader publishes cache-only progress
  and circuit status. Health compares the lease fingerprint to the exact
  currently held lease and checks progress age. Raw tokens and fingerprints
  are not returned to the browser; stale/absent memory-cache reports remain
  uncertain, not healthy.
* Browser operations: administrator invitations/unlock/role changes record
  reasons. Role changes lock active administrators in stable order, recheck
  the actor's current authority, retain an active admin and revoke the target's
  sessions. The page never enables live automation. The production-browser
  acceptance fixture uses a disposable database/vault/account and fixed
  advisory strategy output, retaining real signal persistence, sealed risk
  approval, broker execution and reconciliation.

### 4.11 Security hardening, monitoring, deployment (Phase 8) — implemented

* Login throttling (`api/throttle.py`): fixed-window counters in Redis per client
  address and per username, 429 with `Retry-After` before the password is
  checked; fails open if Redis is down (the account lock still applies).
* Monitoring (`monitoring.py`): `/metrics` behind a bearer token; HTTP counts and
  latency by route template; scrape-time gauges read from the database (kill
  switch, halt, equity, drawdown, open trades, unsettled orders, last
  reconciliation and worker runs, notification failures), so a dead worker shows
  as stale timestamps. Prometheus alert rules in `docker/monitoring/`. Optional
  Sentry with redacted, PII-free events.
* Backups (`scripts/backup.sh`, `restore.sh`): pg_dump custom format, manifest
  of SHA-256 checksums, optional gpg AES-256 encryption, retention; restore
  verifies before touching the database and runs in one transaction.
* Dashboard CSP with per-request nonces.
* Production compose overlay: Caddy (automatic TLS, HSTS) as the only published
  service; read-only root filesystems, all capabilities dropped,
  `no-new-privileges`, memory/CPU limits; Prometheus, Alertmanager and a
  scheduled backup service. Runbooks: [RUNBOOKS.md](RUNBOOKS.md).
* Platform secrets come from the environment or mounted files only. Since
  Phase 12, two kinds of secret are stored in the database, always encrypted
  with the credential vault: MFA seeds and per-organization broker keys (see
  4.12).

Earlier parts of the security model: JWT auth with
role-based access (viewer/trader/admin), Argon2 password hashing, login
rate limiting, encryption of any secret stored in the database (Fernet with a
key from the environment), structured JSON logs with secret redaction,
database backups, health/readiness endpoints, error monitoring hook.

### 4.12 Phases 8–15 additions — implemented

* **Regime engine** (`regime/`): labels each session from completed index and
  sector closes. Human-written rules map a label to entry permission, an
  exposure multiplier and an exit flag; they can only tighten. `unknown` blocks
  entries and never forces exits.
* **Scanner** (`scanner/`): eligibility screen (`scanner/eligibility.py`:
  common stock, exchange, price, liquidity, history, volatility, gaps, spread,
  earnings proximity), then a ranking score. The AI component counts only with
  a calibrated forecast. Runs, candidates and the logged predictions are
  persisted. Scanner and regime code cannot import execution, brokers or
  risk-control services (architecture tests).
* **Exit policy** (`strategies/exits.py`, shared by the backtester and the
  trading loop): trailing, time, trend, regime and earnings exits on completed
  daily candles. A policy exit is a CLOSE order through the risk engine and the
  gateway.
* **Emergency procedure** (`TradingService._emergency`): see RISK_POLICY.md §6.
* **Paper validation** (`execution/validation.py`): backtested, simulated, paper
  and live results are kept in separate categories, and only paper results count.
* **Model monitoring** (`ai/monitoring.py`): resolves logged predictions with the
  training labeller. Computes accuracy, calibration, by-regime performance and
  feature PSI, and emits `model_drift`. Retraining and promotion remain manual
  unless the guarded paper-only lifecycle above is explicitly enabled.
* **Period reports** (`execution/reports.py`): weekly and monthly reports from
  stored records of one mode.
* **Security**: TOTP MFA (`core/totp.py`); admin endpoints require an MFA
  session where configured. Per-user `token_version` revokes tokens. The Fernet
  vault (`core/vault.py`) binds each ciphertext to a purpose. The least-privilege
  DB role comes from `database/roles.py`.
* **Tenancy** (`tenancy/`): organizations, memberships, encrypted broker
  connections (write-only API), tighten-only risk overrides, usage events, and
  PostgreSQL RLS keyed on `app.org_id`/`app.user_id`/`app.platform_admin`. The
  trading tables are **not** tenant-scoped yet (SAAS_READINESS.md).

## 5. Key data flows

**Daily ingestion (Phase 1, scheduled in Phase 6):**
calendar check → for each symbol: last stored bar → fetch increment →
validate → upsert → gap report → ingestion run + audit event.

**Trading cycle (Phase 6):**
clock tick within trading window → freshness gate (quotes/bars not stale,
providers healthy) → build point-in-time context → strategies (+ AI features)
produce signals → signals stored → risk engine evaluates each → approved
orders submitted with idempotency keys → fills/positions reconciled →
notifications → audit trail linking signal → risk decision → order → fills.

**Model lifecycle (Phase 5):**
training job on approved dataset → walk-forward evaluation → candidate stored
→ comparison report vs production → admin approves → promoted; rollback by
re-promoting the previous version.

## 6. Environments and modes

| Mode | Broker | Data | How enabled |
|---|---|---|---|
| `backtest` | backtest engine (simulated fills) | stored bars only, replayed session by session | CLI / API job |
| `paper` (default) | none, simulated, or Alpaca paper API (`BROKER`) | live/delayed provider data | default `TRADING_MODE`; the only mode staging accepts |
| `live` | Alpaca live API | live provider data | env flag + confirmation phrase + admin authorization + paper record (never automatic) |

## 7. Security model

* Secrets only in environment variables or a secrets manager; `SecretStr`
  everywhere; redaction filter on all logs; `.env` git-ignored.
* Authentication: OAuth2 password flow issuing short-lived JWTs (HS256,
  secret from env; startup fails in staging and production without one).
  Optional TOTP MFA, required for administrator actions in staging and
  production; tokens are revocable per user.
* Database: migrations run as the schema owner; the API and worker connect as a
  role without SUPERUSER or BYPASSRLS (production compose and Azure plan).
* Authorization: `viewer` (read), `trader` (run ingestion/backtests, dry-run
  risk evaluations, turn the kill switch on, manage paper trading), `admin`
  (users, turning the kill switch off, resetting halts, live authorization,
  model promotion).
* Audit: logins, user changes, config loads (with hash), ingestion runs,
  and from later phases every signal, risk decision, order, mode change and
  model promotion.

## 8. Independently developable and testable components

| Component | Depends on | Testable in isolation with |
|---|---|---|
| Trading calendar | — | published exchange schedules |
| Config / live gate | — | env fixtures |
| Each data provider | HTTP client | mocked HTTP responses (respx) |
| Validation & data quality | calendar | synthetic bars |
| Repositories / migrations | database | PostgreSQL or SQLite |
| Indicators | — | hand-computed values, causality tests |
| Each strategy | indicators | synthetic price paths |
| Backtester | strategies, cost model | deterministic synthetic series with known outcomes |
| Risk engine | config only | portfolio/order/market fixtures; thresholds at, below and above each limit; 400 random proposals |
| ML pipeline | features, data access | leakage tests, synthetic labelled data |
| Brokers | HTTP client | mocked broker API; Alpaca paper account for integration |
| Notifications | — | fake SMTP |
| Dashboard | API contract | mocked API |

## 9. Architecture decisions

| Decision | Choice | Reason |
|---|---|---|
| ORM mode | Sync SQLAlchemy 2 + psycopg 3 | simpler transactional correctness; workload is batch |
| Calendar | in-house NYSE rules | avoid dependency lag behind pandas releases; fully tested |
| Domain objects | frozen dataclasses | fast, immutable, no hidden coercion of market data |
| API schemas | Pydantic v2 | validation at the boundary |
| Prices in DB | `NUMERIC` (returned as float for analytics) | exact storage; money accounting (Phase 6) uses `Decimal` end to end |
| Job coordination | Redis locks + single active worker | prevents double ingestion and double order submission |
| Order idempotency | write-ahead journal + deterministic `client_order_id` + unique risk-decision keys | a crash, a restart or a second process cannot send an order twice |
| Submission retries | look up by `client_order_id` before any re-send; unclear → `unknown` | a lost reply must never become a second order |
| Live promotion | operator-only settings + admin authorization bound to the config hash | no automatic paper→live switch; a config change needs re-authorization |
| Index data | ETF proxies | universally available, tradable, same pipeline |
| ML library | scikit-learn only (incl. histogram gradient boosting) | one pinned dependency; deterministic; no native GPU stack; artifacts tied to one version |
| Model artifacts | signed pickles in PostgreSQL | backed up with the registry; HMAC verified before unpickling; no shared file volume |
| Local sentiment | finance lexicon with negation | transparent and auditable; no model download; replaceable by a transformer behind the same interface |

## Daily market scanner

The daily scanner extension reuses the existing strategy, indicator, forecast,
regime, ingestion and independent risk engines. Reference-account risk
previews do not mint execution approvals. New `scanner_evaluations` records
retain full per-symbol input/decision snapshots; append-only `scanner_settings`
records retain scanner-only configuration revisions.

`UniverseService` discovers current provider assets, enriches listing/tradability
facts, optionally ingests completed bars and events, and reports scope/coverage.
`ScannerService` screens validated history, runs enabled swing strategies
with scanner-only quality gates, calls the independent pure risk
engine, and objectively ranks qualifying setups. AI forecasts cannot change
objective scores or bypass sizing. Missing forecasts remain unavailable.

Migration 0012 adds per-symbol evaluations, compressed input-bar archives,
configuration revisions, partial status, and database-enforced session claims.
Every run archives its configuration, indicator/strategy/risk decisions, model
versions, regime and input fingerprint. Default runs are session-idempotent;
explicit reruns append history and cannot overlap another running scan.

Authenticated `/api/v1/scanner` routes serve the `/scanner` dashboard, manual
jobs, configuration and audit history. The existing worker performs ingestion
and analysis after close; scanner exceptions remain retryable and terminal
partial/failed results remain visible. Notification events use existing delivery
and deduplication. No scanner dependency can submit orders or mint approvals.

### Paper next-session bridge

Migration 0017 adds immutable `session_watchlists` and nullable order foreign
keys to the snapshot and scanner candidate. Legacy orders keep null IDs.
`execution/watchlist.py` reads persisted scanner evidence, not scanner execution
callbacks; architecture tests prohibit broker, gateway and risk-control access.
Snapshot creation is paper-only and audited with actor/reason. Authenticated
`GET /api/v1/autopilot/watchlist` is read-only, including in live mode, and
does not create an empty snapshot.

`autopilot.universe_mode` selects `static`, `scanner` or the default `both`;
`max_scanner_symbols` defaults to 20. At the first cycle's news refresh (or the
first direct cycle), selection is frozen for the exchange session. The latest
completed or partial scan must be for exactly the previous exchange session,
use that session's completed bar and have completed before the current open.
The current versioned scanner minimum score, explicit published/tradable/not-
halted evidence, active instrument and point-in-time earnings exclusions are
checked before rank-order capping. Both-mode overlap retains candidate provenance.
Snapshot details retain exclusions, scanner settings version and config hash.
No eligible prior scan means a static fallback with one audit/notification;
a valid scan with zero eligible candidates does not trigger fallback.

Paper signal generation uses selected symbols plus held positions. An empty
selection with no holdings skips signal generation rather than invoking its
static-default behavior. Entry membership is checked before risk evaluation;
every actual order still needs a sealed risk approval. The write-ahead entry
journal and bracket legs retain watchlist/candidate IDs; exits remain linked
through their trade's entry order. Daily ingestion, gap recovery and ancillary
feeds include selected and held symbols outside the static universe. Snapshots
cannot be rewritten by intraday scans or configuration changes.

Integration is covered by automated synthetic-data workflows, not independently
validated market results. See [DAILY_SCANNER.md](DAILY_SCANNER.md) and
[SCANNER_VALIDATION.md](SCANNER_VALIDATION.md).

## Isolated worker replay

`execution/replay.py` composes the actual application services, `TradingWorker`
and `SimulatedBroker` in a newly migrated database and durable account file.
It refuses configured live mode before creating records, reads only source
market tables, disables external delivery/heartbeats and never constructs an
external broker. `execution/replay_data.py` is a network-free feed adapter with
no broker or risk-control dependencies (architecture-tested). Existing
scanner/AI/regime boundaries and gateway-only sealed submission remain intact.

The injected clock runs scheduled jobs across exchange sessions; simulated
protective stops process independently of API reachability. Oracle checks
inspect local exchange state rather than treating an unavailable API as proof
of protection. Effective configuration and input fingerprints, audit records,
job completeness, protection/duplicate/approval checks and final reconciliation
are persisted. Replay is always categorized as simulated, never real paper
validation. See [REPLAY.md](REPLAY.md) for precise fidelity limits.
