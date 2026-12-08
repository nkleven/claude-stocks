# Daily US Market Scanner

## Design and implementation plan

This milestone extends the existing Python/FastAPI/SQLAlchemy backend and
Next.js dashboard. It never submits orders or enables live trading.

Baseline on 2026-12-07: 906 backend tests passed, 10 infrastructure-dependent
tests skipped; 25 frontend tests passed and TypeScript checking passed.

| Phase | Reuse | Changes |
|---|---|---|
| A/B: architecture | ScannerService, ScannerRun, ScannerCandidate | Preserve existing endpoints and history; extend audit snapshots and run lifecycle |
| C: universe | Providers, InstrumentRepository, IngestionService, load_daily | Provider-wide listing discovery, read-only tradability facts, explicit scope/completeness, validated completed daily bars |
| D: strategies | Causal indicators; momentum, breakout, trend_following, pullback | Complete indicator snapshots and additional scanner-only quality checks; do not change trading/backtest strategies |
| E: ranking | Candidate value object | Eight configurable objective categories; no AI scoring credit |
| F: risk | Independent RiskEngine and immutable RiskConfig | Hypothetical next-session, cash-only reference-account preview; never mint an approval |
| G/H: intelligence | Forecast suite, model registry, regime engine, stored events | Versioned forecasts, deterministic forecast narrative when available, explicit missing-model status, point-in-time events |
| I: persistence/API | SQLAlchemy, Alembic, existing role dependencies | Complete evaluations, immutable input/config/risk snapshots, run leases and reruns, paginated history/config/status/candidates |
| J: dashboard | Shell, authenticated API client, UI components | Dedicated scanner page, detail chart, sortable/filterable table and history |
| K: operations | Worker leader lock, ingestion retries, EventSink, email | Analysis-only daily/manual workflows, completeness propagation, deduplicated completion/failure notifications |
| L: validation | pytest, deterministic fixtures, Vitest, TypeScript, Ruff | Phase-focused tests, full regression, migration checks and real historical-data checks when available |

## Provider limitations

Alpaca now provides read-only `/v2/assets` discovery via its paper endpoint,
in addition to bars, quotes and news. Its `us_equity` class does not establish
common-stock type; type stays unknown rather than incorrectly classifying ETFs.
Polygon supplies paginated common-stock references but does not establish
brokerage tradability. When both are configured, their complementary facts are
merged. Neither provides definitive halt state through these reference methods;
unknowns are recorded and zero-volume/latest-bar checks provide an additional,
not conclusive, safeguard.

Earnings/news refresh uses existing providers with those capabilities. Missing
event coverage, VIX, or economic calendars are explicitly unavailable; absent
events are never a promise that there is no event risk. IEX is single-venue data,
not consolidated US volume. Subscription limits may prevent full coverage.
Historical membership/tradability cannot be inferred from today's directory.
Historical provider-discovery requests are therefore partial.

## Configuration and local execution

The safe shipped scope is `universe_source: stored` and
`refresh_market_data: false`. Stored mode evaluates imported/stored symbols,
but always reports partial US-market coverage. Default unknown tradability is
excluded. It is normal to obtain zero candidates without provider asset facts.
Explicit `allow_flagged` policies are analysis compromises, not proof of
eligibility. For strict full-market screening set:

```yaml
scanner:
  universe_source: provider
  refresh_market_data: true
  unknown_listing: exclude
  unknown_tradability: exclude
```

These are overrides to the existing scanner section, not a replacement for the
whole trading configuration. Configure Alpaca data/paper credentials and Polygon
metadata credentials through environment settings, never committed files.
The routed `bars` provider must support asset discovery. CSV alone cannot
establish a current US listing universe or account tradability. At least
252 completed sessions and complete benchmark data are required by default.
Broad-market/sector references are ingested alongside the discovered universe.
Initial backfills are rate-limited and may be slow; subsequent runs ingest
incrementally. History reads use 250-symbol window-function batches.

Use the existing installation/environment setup, then:

```bash
trading init-db
trading scanner status
trading scanner run
trading scanner show
trading scanner run --rerun
```

The scanner works without a configured execution broker. The existing
`trading worker run` infrastructure runs its post-close ingestion/analysis
schedule (17:00 America/New_York by default) and also retains its separately
configured trading responsibilities; scanning does not activate those.
Manual intraday runs use only the last completed session, never today's
unfinished candle. Holidays, weekends and early closes use the existing NYSE
calendar. Session claims prevent duplicate scheduled/manual runs. Explicit
reruns append a new run without deleting old results.
Current runs capture their decision cutoff after provider preparation, so newly
ingested event facts are usable. An explicit historical `as_of` remains fixed
and refuses event/model facts first learned after that cutoff. A refresh crossing
a completed-session boundary fails explicitly rather than mixing sessions.

## APIs and dashboard

All routes below are under `/api/v1/scanner` and require existing authentication:

| Routes | Role / behavior |
|---|---|
| `GET /status`, `/latest`, `/market-regime`, `/config` | Viewer: status, freshness, analysis and settings |
| `GET /history`, `/runs` | Viewer: limit/offset and session/status filters; history returns an items envelope |
| `GET /candidates`, `/candidates/{symbol}` | Viewer: ranked results or run-specific detail/history |
| `GET /runs/{id}`, `/runs/{id}/evaluations` | Viewer: immutable audit and paginated/filterable exclusions |
| `GET /performance` | Viewer: resolved calibrated-model Brier score/count; no invented scanner trading returns |
| `POST /run?rerun=false&background=false` | Trader/admin: synchronous run or existing background job infrastructure |
| `PUT /config` | Admin: append-only scanner config revision; cannot modify independent risk policy |
| `POST /runs/{id}/recover` | Admin: explicitly fail a sufficiently old abandoned running job |

`/scanner` displays market evidence and freshness, sortable/filterable top
candidates, RSI/ADX, risk sizing, run history, per-candidate moving-average chart,
scoring, events, forecasts, rank history and exclusions. Historical/synthetic/
delayed data and backtest simulations are distinguished from live brokerage
and paper execution. There are no buy/sell/order controls.

The paper execution-side bridge can consume these published results for the
next session. It freezes score-qualified, explicitly tradable candidates with
no earnings exclusion, never a scan from an older session or one completed
after the next open. Missing eligible scans notify and fall back to the static
universe; a valid empty scan is not a failure. The default combines static and
scanner symbols, capped at 20 scanner additions. Every entry still requires a
fresh signal and independent sealed risk approval; scanner previews grant none.
Watchlist and candidate IDs are retained on entry/protective orders. See
[the bridge architecture](ARCHITECTURE.md#paper-next-session-bridge).

## Auditing, AI and operations

Runs have `running`, `succeeded`, `partial` or `failed` status. `succeeded` means
the configured provider discovery/data coverage completed, not a claim that the
provider universe represents every possible US listing. Missing provider data,
truncation, unsupported historical scope or stored-only scope is not silently
called a complete full-market scan. Every evaluated symbol retains its inputs,
rejections, flags and strategy decisions. Run audits retain configuration,
timestamps, strategy/model versions, regime, provider/feed information, errors
and input hashes. Compressed OHLCV snapshots preserve the exact indicator window.
HTTP request deltas include preparation and spread checks. They use shared
process counters and can include concurrent requests; they are operational usage
estimates, not billing records.

`ScannerService.replay(run_id)` verifies archived input integrity and recomputes
technicals/objective scoring offline. It does not retrain model artifacts or
reconstruct unavailable historical universes. Full reproduction also requires
the exact signed model artifacts and strategy implementation versions.

The existing XGBoost walk-forward/calibration/registry architecture is reused.
Forecasts require validated production models available at decision time;
unavailable models leave null outputs and the rule engine continues. Objective
scores never use AI confidence. The AI summary, when forecasts exist, is a
deterministic rendering of those numerical estimates, not an independently
validated LLM opinion. No real-data-trained model is supplied. Monitoring
reports resolved predictions only, not a guarantee of success.

Each published candidate passes the independent risk engine using an explicitly
hypothetical empty $20,000 cash reference account. Proposed quantity includes
spread/slippage allowances, risk and exposure caps, cash and regime constraints.
The list is not a combined portfolio. Existing holdings/losses/controls require
separate execution-time checks. Stops do not guarantee fill prices. See
[RISK_POLICY.md](RISK_POLICY.md) and [SCANNER_SCORING.md](SCANNER_SCORING.md).

Existing email settings (`SMTP_HOST`, `SMTP_FROM`, `NOTIFY_EMAIL_TO`, optional
credentials/TLS) and `notifications.disabled_kinds` control scanner events:
`scanner_completed`, `scanner_failure`, `scanner_rank_change`,
`market_data_failure`, `scanner_risk_failure`. Identical session events
use persistent dedup keys, including explicit reruns beyond the normal
notification window; failed delivery can be retried. Dashboard/history exposes
terminal partial/failed scans;
transient failures use existing provider retries and worker retry scheduling.

Implementation and validation evidence is maintained in SCANNER_VALIDATION.md.
