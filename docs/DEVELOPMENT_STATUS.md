# Development Status and Readiness Assessment

Assessment date: 2026-12-07. This is the Phase 15 readiness assessment. It is
based on the code and on tests run in this environment. A feature is called
*implemented* only when its code exists **and** a test exercises it. Anything
that depends on an outside system this environment cannot reach is called
*unverified*.

**Paper autopilot update, 2026-12-08:** all thirteen implementation layers are
complete. Current verification and remaining external acceptance are recorded
in [the final delivery section](#deployment-monitoring-and-final-acceptance-delivery-layer-13).
Sections 1-6 retain the original assessment snapshot; the chronological
increment sections below describe the subsequent changes.

## 1. Verdict

| Use | Ready? | Why |
|---|---|---|
| Local development, research, backtesting on your own data | **Yes** | Tested end to end on synthetic data |
| Paper trading on an Alpaca paper account (one operator) | **Ready to start the validation program, not validated** | Code paths tested against a simulated broker and mocked HTTP. On 2026-12-07 the adapter read and reconciled the real Alpaca paper account and ingested real data. No paper order has been placed. The program needs a continuously running host |
| Live trading | **No** | No paper track record (0 paper trades). Requires the paper-validation program, the live gate, and an explicit administrator authorization. None of these has happened |
| Production deployment (single host) | **Technically deployable for paper trading** | Hardened compose stack, TLS, least-privilege DB role, backups, monitoring. No external penetration test |
| Azure deployment | **Plan and templates only** | Not deployed; no Bicep |
| SaaS for other customers | **No** | Trading tables are single-account; regulatory status unresolved. See SAAS_READINESS.md |

**Nothing here is evidence of profitability.** Backtests on real data
(2021–2026, [BACKTEST_RESULTS.md](BACKTEST_RESULTS.md)) show small edges far
below buy-and-hold, and **no strategy passes the walk-forward out-of-sample
rules**. No model has been trained on real data.

## 2. Test evidence (this environment)

This table is the earlier assessment snapshot. The latest 2026-12-08 results
are in the paper autopilot increments below.

| Suite | Result |
|---|---|
| Backend `pytest`, SQLite | 903 passed, 10 skipped (the skips need PostgreSQL or Redis) |
| Backend `pytest`, PostgreSQL 16 + Redis 7 | 913 passed, 0 skipped (includes the RLS and least-privilege role tests) |
| Frontend `vitest` / `tsc --noEmit` | 25 passed / clean |
| `ruff check`, `ruff format --check` | clean |
| Alembic `upgrade head` → `check` → `downgrade` on PostgreSQL | clean for migrations 0009–0011 |

Baseline at the start of this work: 750 passed (SQLite).

## 3. Phases 8–15: what was built and verified

| Phase | Implemented and tested | Not done / limits |
|---|---|---|
| 8 AI and regime | XGBoost estimator (pinned version per artifact); `direction`, `forward_return` and `adverse_move` targets; 2/5/10-session suite with a combined forecast; calibration; purged walk-forward validation; manual approval and promotion; regime engine (5 labels + `unknown`), with tighten-only exposure rules | Never trained on real data. Model confidence is a calibrated *estimate* on past data, not a verified probability |
| 9 Scanner, strategies, exits | Eligibility screen and ranking scanner (persisted runs and candidates); pullback strategy (8 strategies in total); one exit policy (trailing, time, trend, regime, earnings) shared by the backtester and the trading loop; worker `market_analysis` job | No point-in-time universe source and no delisted-symbol data (survivorship bias in backtests) |
| 10 Risk | Spec limits; aggregate open risk; sector and correlation caps; idempotent emergency procedure (cancel entries, then hold or flatten only when safe); notifications for rejected orders, partial fills, market-data failures and drift | Trailing stop enforced on daily closes, not at the broker |
| 11 Paper validation and learning | Validation evaluator with separate result categories (backtested / simulated / paper / live); prediction logging and outcome resolution; calibration and PSI drift monitor; manual retraining, versioning and rollback | 0 paper trades. Retraining is manual by design (no unattended promotion) |
| 12 Security | TOTP MFA (required for admins in staging and production); hashed one-use recovery codes; cookie/CSRF browser sessions; API-wide rate limits; dependency scanning CI; token revocation; encrypted vault; least-privilege DB role; secret scan | External penetration test and hosted CI execution unverified; see SECURITY_REVIEW.md |
| 13 Cloud | Staging environment (hardened, paper-only in code); environment templates and Azure Container Apps templates validated by tests; worker liveness endpoint; DEPLOYMENT_AZURE.md | Not deployed; no Bicep; `verify-full` TLS to PostgreSQL not verified |
| 14 SaaS foundation | Organizations, memberships, per-org encrypted broker connections (paper and live separate), tighten-only risk overrides, usage events, RLS | Trading engine not tenant-aware; no billing (not requested) |
| 15 Assessment | This document; RUNBOOK.md; weekly and monthly reports (API, CLI, worker e-mail) | Dashboard has no scanner, regime, monitoring, audit or report pages |

## 4. Spec requirements: status

| Area | Status |
|---|---|
| Market data, point-in-time, quality checks | Implemented. Providers verified only against mocked payloads |
| Strategies, scanner, ranking | Implemented |
| AI predictions (no prediction without data) | Implemented. Missing or stale models or data are reported as missing (null), never estimated |
| Risk engine independent of AI | Implemented. Architecture tests forbid AI, scanner and regime code from reaching brokers or risk controls |
| Execution: idempotency, partial fills, rejections, reconciliation | Implemented (simulated broker and mocked Alpaca) |
| Backtest / paper / live separation | Implemented. Separate modes, categories and reports |
| Emergency procedure | Implemented (RISK_POLICY §6) |
| Notifications (§15) | Opportunities, orders, partial fills, rejections, stops, halts, data failures, broker failures, drift, downtime (Prometheus rules), emergency, daily/weekly/monthly summaries. E-mail only |
| Dashboard | 6 pages. Missing: scanner, stock analysis, regime, monitoring, audit, reports |
| Security (§12) | S3-S6 implemented and locally checked; S8 external penetration test remains open. See SECURITY_REVIEW.md |
| Cloud (§13) | Design and validated templates. Not deployed |
| SaaS (§14) | Foundation only |

## 5. External dependencies never exercised here
- Alpaca live trading. The paper account (read and reconcile only) and
  market data were exercised on 2026-12-07; order placement was not.
- Polygon, Finnhub, Alpha Vantage, SEC EDGAR.
- SMTP delivery.
- Sentry.
- Azure.

The integration code for each is tested against recorded or mocked responses
only.

## 6. Next steps, in order
1. Done 2026-12-07: paper keys, about 6.4 years of IEX history, backtests and
   walk-forward (BACKTEST_RESULTS.md). Next: improve the strategies (a
   point-in-time universe, SIP data, sector data, drop `pullback`) and re-run
   walk-forward before relying on any of them.
2. Start the 90-day paper-validation program (PAPER_TRADING_VALIDATION.md).
   Review it weekly; fix execution bugs before counting further days.
3. Verify deployed security controls S3 (cookie sessions), S4 (API rate limits) and S6
   (dependency scanning) before exposing the dashboard beyond a private network.
4. Add the missing dashboard pages (scanner, regime, monitoring, reports, audit).
5. Only after the program reports `criteria_met`, and only by a deliberate
   administrator decision, consider live trading with minimal capital. Passing
   paper validation does not guarantee live profitability.
6. SaaS work (SAAS_READINESS.md §3) only after a legal review of the regulatory
   model.

## Daily scanner milestone

Implemented: provider-universe discovery/enrichment, completed-bar screening,
four existing swing strategies with additional quality gates, eight-category
objective scoring, independent hypothetical risk sizing, point-in-time
forecast/event controls, regime evidence, immutable evaluations, authenticated
APIs, dashboard, scheduling, deduplicated notifications and abandoned-run recovery.
The dashboard includes market evidence, historical/ranking views, exclusions,
and resolved-model monitoring without inventing trading returns.

Automated ingestion-to-API and worker-to-scanner workflows exercise real
strategies on labeled synthetic bars, including persistence, replay, duplicate
prevention and zero orders. Frontend tests, type checking and production build
pass; migration 0012 upgrade/downgrade/upgrade matches ORM metadata.

**External acceptance remains open:** no independently verified real historical
dataset, full-market production run, validated real-data model or SMTP delivery
was available in this environment. No profitability or live-trading readiness
claim is made. See [SCANNER_VALIDATION.md](SCANNER_VALIDATION.md).

## Paper autopilot backbone (PR 1 of 13)

Verified on 2026-12-08. **Only A1 is implemented in this increment**, not the
fully automated app described in the new prompt.

- Migration 0014: persisted paper autopilot state, operator intent, actor,
  reason and timestamp. Initialization, pause/resume, observed halts and clean
  leader shutdowns are audited. Restart preserves an operator's pause.
- Authenticated `GET /api/v1/autopilot`: state/reason, next job and time, last
  run per job, and NYSE clock. Trader `POST /pause` and `/resume`: paper-only,
  reason required. Resume never clears risk halts or the kill switch.
- Entry-only pause checks before risk proposals and immediately before entry
  submission. Reconciliation, strategy/policy exits, protective broker stops,
  ingestion, analysis and reporting continue. Already-submitted entries may
  still fill. Every submitted order retains its sealed risk approval.
- Shared schedule timing, retry/deduplication and ingestion dependencies.
  Default Compose worker in local, production and NUC stacks, private health
  probe on port 8081, restart on process exit. The default Docker command refuses
  non-paper mode before constructing a broker. Example installs use the
  simulated broker; application Settings still default to no broker.
- New architecture rules prevent autopilot/schedule code from reaching
  brokers, the gateway, live authorization or risk mutation/approval code.
  The live gate, risk engine and hard-ceiling configuration are unchanged.

### Latest verification

| Check | Actual result |
|---|---|
| Full backend, SQLite | **1,028 passed, 11 skipped** (PostgreSQL/Redis/client-tool requirements and missing shellcheck) |
| Full backend, isolated PostgreSQL 16 + Redis 7 | **1,038 passed, 1 skipped** (shellcheck not installed) |
| New A1 regression cases | **27** across API, worker, architecture, migration and rendered Compose tests |
| Final targeted A1 checks, SQLite | **78 passed** |
| Migration 0014 upgrade/downgrade/upgrade + Alembic ORM check | passed on both SQLite and PostgreSQL |
| Production/local/NUC Compose rendering | passed; worker is unprofiled, paper-only and health-probed in all three |
| `ruff check .`, `ruff format --check .` | clean |
| Frontend Vitest / `tsc --noEmit` / Next.js production build | **37 passed** / clean / passed |

The PostgreSQL verification also exercised the existing plain/encrypted backup
restore tests using that isolated server's PostgreSQL 16 client tools. It does
not verify nightly backups on an actual deployed host.

### Still outstanding

At the end of PR 1, PRs **2–13** were outstanding: self-healing (including a mechanism to
restart an unhealthy Docker container and external heartbeat), strategy
defaults/performance/auto-bench, scanner trading bridge and session watchlists,
60-session replay and chaos tests, hot settings/profiles/paper reset, S3–S6
security fixes, setup wizard, home controls/SSE, remaining dashboard pages and
UX, digest/webhooks, opt-in model maintenance and deployment/monitoring.

The current dashboard flow is unchanged; pause/resume is API-only until its
UI increment. Docker's restart policy restarts an exited process, **not** an
unhealthy container. Real Alpaca order placement, continuously operating
worker/host, SMTP delivery, setup-under-10-minutes and the 60-session acceptance
criteria remain **unverified**. There are still **0 verified real paper trades**;
synthetic/simulated tests are not paper-validation evidence or evidence of profit.

## Paper self-healing (PR 2 of 13)

Migration 0015 adds persisted broker suspension and ancillary worker jobs.
Paper-only recovery repairs interior daily-bar gaps with a bounded lookback
and retry count, and skips unresolved symbols rather than halting every symbol.
News runs each cycle; earnings/instruments weekly. Missing optional feeds are
explicitly reported. Failed later ingestion cannot erase an unresolved gap.

Broker suspension is independent of manual pause. Only clean reconciliation
and a healthy broker clock release it; transitions are audited/notified.
Existing backoff and circuit breakers remain in use; uncertain order submissions
are never blindly retried. A previous-session paper daily-loss halt clears only
after clean pre-open/current reconciliation and safe current loss limits.
Drawdown high-water marks, drawdown halts and the kill switch are preserved.

The paper Docker command has a separate progress watchdog that exits a stalled
process for Docker restart. Optional empty HTTPS heartbeat pings are bounded,
refuse redirects, and do not log the secret URL. Architecture tests isolate
data recovery and health helpers from brokers and risk-control code.

Verification so far: full SQLite suite **1,047 passed, 14 skipped**
(PostgreSQL/Redis, Compose plugin and shellcheck requirements); final targeted
recovery/notification/architecture/API suite **65 passed on each database**;
full isolated PostgreSQL 16 + Redis 7 suite **1,060 passed, 1 skipped**
(shellcheck unavailable), including rendered Compose and encrypted backup/restore
checks; frontend **37 passed** and TypeScript clean. Ruff check/format are clean.
Migration 0015 upgrade/downgrade/upgrade and ORM consistency are exercised by
the recovery suite.

At the end of PR 2, PRs **3–13** remained outstanding. The dashboard/setup flow was unchanged.
No actual host stall, Alpaca outage/order, external heartbeat service or e-mail
delivery was injected against a deployed host. There remain **0 verified real
paper trades** and no completed 60-session acceptance replay.

## Paper strategy evidence (PR 3 of 13)

Migration 0016 persists disable-only paper strategy controls. Defaults now
disable `pullback`, `ma_crossover` and `mean_reversion`, retain the three requested
research candidates and the existing `momentum`/`volume` settings, and explicitly
warn that none passed walk-forward.

The authenticated strategy-evidence API separates broker histories and reports
modeled after-cost expectancy, win rate, profit factor, realized drawdown and
priced/unpriced sample counts. Costs reuse validation's conservative model;
no actual fees/impact or missing equity baselines are invented. Optional
auto-bench (off by default) needs at least 20 priced closed trades. It only
disables entries, with a second check immediately before sealed submission;
exits/stops continue. Reviews and transitions are audited, bench transitions
notified. Explicit trader resume starts a new review sample without deleting
historical results. Every mutation refuses live mode; architecture tests
forbid access to brokers and risk-control code.

| Check | Actual result |
|---|---|
| Full backend, SQLite | **1,060 passed, 11 skipped** (PostgreSQL/Redis and shellcheck prerequisites) |
| Full backend, isolated PostgreSQL 16 + Redis 7 | **1,070 passed, 1 skipped** (shellcheck unavailable) |
| New strategy-evidence cases | **10**, including cost-sensitive bench, sample/broker isolation, drawdown with positive expectancy, human sample restart, live refusal, entry-only exits, approval race, API roles and migration |
| Final targeted PostgreSQL suite | **83 passed** |
| Migration 0016 downgrade/upgrade/ORM comparison | passed on SQLite and PostgreSQL |
| Frontend Vitest / TypeScript | **37 passed** / clean |
| Ruff check/format and diff checks | clean |

Default-contract fixtures were updated for the intentional five-enabled/three-
disabled configuration; standalone backtest/signal parity still explicitly
exercises a disabled research strategy. No paper track record or profitability
claim is made. At this layer, PRs **4–13** remained outstanding, including the scanner bridge,
replay, hot settings, security and dashboard flows. The new controls are API-only
until those UI layers, and there are still **0 verified real paper trades**.

## Paper scanner watchlists (PR 4 of 13)

Migration 0017 freezes one immutable watchlist per paper exchange session and
links entry/protective orders to its snapshot and scanner candidate. Default
`both` combines static symbols with up to 20 score-qualified, explicitly
tradable candidates without earnings exclusions. Only the exact prior session's
completed scan, finished before the current open, is eligible. Missing, failed,
old or late scans cause an audited/notified static fallback; a valid empty scan
does not. Frozen selections cannot be changed by intraday scans/settings.

Signals and data feeds include selected/held symbols outside the static
universe. Empty scanner selections never silently invoke the signal generator's
static default, and exits for previously opened positions remain managed.
The scanner still cannot submit or approve orders. The execution-side bridge
has no broker/risk-control access; every entry retains sealed risk approval.
Read-only authenticated watchlist inspection is available without creating
snapshots; mutations refuse live mode. The live gate and risk engine are unchanged.

There are **24 new cases**, including all three universe modes, stale/late scan
fallback and deduplication, eligibility/earnings exclusions, rank/cap/overlap,
versioned scanner thresholds, empty-list exits, dynamic recovery symbols,
API authorization/provenance, live refusal, architecture boundaries, populated
migration round trip, and the actual ingestion/scanner/strategy/risk/simulated-
broker path across sessions. A focused SQLite workflow/API/notification/Compose
selection passed **54 tests**. Full-suite results are recorded below after the
final verification run:

| Check | Actual result |
|---|---|
| Full backend, SQLite | **1,084 passed, 11 skipped** (PostgreSQL/Redis and shellcheck prerequisites) |
| Full backend, isolated PostgreSQL 16 + Redis 7 | **1,094 passed, 1 skipped** (shellcheck unavailable) |
| Migration 0017 populated downgrade/upgrade/ORM comparison | passed on SQLite and PostgreSQL |
| All three default-worker Compose configurations | passed |
| Frontend Vitest / TypeScript | **37 passed** / clean |
| Ruff check/format and diff checks | clean |

PRs **5–13** remain outstanding: replay/chaos, settings/reset, security, setup,
dashboard/SSE and remaining UX, digests/webhooks, model lifecycle and operations.
There are still **0 verified real paper trades**; synthetic workflow fills are
not paper-validation evidence.

## Real-worker replay and chaos (PR 5 of 13)

`trading replay --start YYYY-MM-DD --end YYYY-MM-DD` drives the actual
`TradingWorker` against a read-only snapshot of stored market data, a separate
migrated SQLite journal and a durable simulated account. Configured live mode
is refused before target creation. External broker/provider construction,
SMTP and heartbeat delivery are disabled. Original data availability is
preserved, including delayed provider-supplied bars/news. These domain fields
reuse existing database columns, so this layer needs no schema migration.

Evidence includes input/effective-configuration fingerprints, source coverage,
persisted audit/order/job records and a JSON verdict. Every checkpoint checks
stop coverage against the local exchange oracle. Duplicate/unjournaled orders,
missing approvals, missing mandatory jobs, unresolved failures and unsettled
final reconciliation fail acceptance. Zero order-path coverage is explicitly
`inconclusive`, not a pass. A negative oracle test detects removed protection;
a success-shaped job response cannot hide missing persisted reports.

### Verified 60-session scope

Two actual-worker runs cover **2024-01-16 through 2024-04-10** (60 NYSE
sessions, crossing DST and holidays). The explicitly synthetic fixture has
600 warm-up sessions, one trading symbol plus 15 benchmark/sector references,
one news item and one known future earnings record. It uses real configured
strategies/risk/regime/scanner services but a tightened **09:45–10:00 ET**
trading window. It does **not** prove all-day intraday execution realism.

| Observed evidence | Clean run | Combined transient-failure run |
|---|---|---|
| Protection checkpoints | 6,267 | 6,267 |
| Trading cycles / ingestion attempts | 120 / 60 | 121 / 61 |
| Analysis jobs / daily reports | 60 / 60 | 60 / 60 |
| Parent orders / closed round trips | 5 / 2 | 5 / 2 |
| Observed failed jobs | 0 | 2, both recovered |
| Missing jobs / unresolved failures / invariant violations | 0 / 0 / 0 | 0 / 0 / 0 |
| Final reconciliation | `ok` | `ok` |

The combined run injects broker/provider outages, Redis leader-transport loss
and cold reconstruction of the worker/container/broker. Focused cases also
exercise a lost submit acknowledgment, Redis loss **between sealed approval
and submission**, and an actual Linux child-process **SIGKILL after durable
submission**. Restart reconciles without resubmitting. Clock-driven halt tests
prove daily-loss recovery after clean pre-open/open checks, while drawdown and
the kill switch remain blocked. Replay architecture rules retain advisory-only
AI/scanner/regime boundaries and simulator-only composition.

The final focused replay/ingestion/architecture selection passed **69 tests**
(the two long acceptance cases were run separately and both passed).
See [REPLAY.md](REPLAY.md) for reproduction and exact fidelity limits.

| Check | Actual result |
|---|---|
| Full backend, SQLite | **1,108 passed, 11 skipped** (PostgreSQL/Redis and shellcheck prerequisites) |
| Full backend, isolated PostgreSQL 16 + Redis 7 | **1,118 passed, 1 skipped** (shellcheck unavailable) |
| New regression cases relative to PR 4 | **24** |
| Frontend Vitest / TypeScript | **37 passed** / clean |
| Ruff check/format and diff checks | clean |

Both full runs included one Python warning about forking a multithreaded
test process. The crash helper was subsequently changed to **spawn** a fresh
process, and that replacement passed separately on SQLite and PostgreSQL
without that warning. The full suites were not rerun after this test-only
mechanism change.

PRs **6–13** remain outstanding: settings/profiles/paper reset, S3–S6 security,
setup, home/SSE and remaining dashboard UX, digests/webhooks, model lifecycle
and deployment/monitoring. Browser wizard/control-center/forced-cycle/journal/
kill-switch acceptance and its Playwright CI coverage remain pending until
the UI layers. No external host, SMTP delivery, real Alpaca order placement or
setup-under-10-minutes acceptance was verified. There are still **0 verified
real paper trades**; these two simulated trades per run do not advance the
90-day program and do not demonstrate profitability.

## Hot settings, risk profiles and paper runs (PR 6 of 13)

Migration 0018 adds append-only settings versions and cycle configuration hashes.
Migration 0019 adds paper-run labels, resumable reset requests and run-scoped
account/order/trade/decision/reconciliation/job evidence. YAML remains the
reviewed baseline. Settings can edit only allowlisted paper options, with
optimistic version checks, previewed diffs, reason/actor and audited rollback.
Risk ceilings, liquidity floors and narrower trading windows are validated on
every save and load. A separate reviewed eight-position UI ceiling permits the
requested Active preset while Balanced still defaults to five positions.

The worker reloads an immutable service bundle at the next tick without losing
broker/account state, provider transports, vault or model signing keys. Every
cycle records its hash. In-flight work retains its bundle and session watchlists
stay frozen. Disabling strategies preserves shared policy exits. Human strategy
unbenching is explicit and atomic with a settings save, never an implicit effect
of rollback. Live mode ignores the overlay and refuses all new mutations.

The responsive **Settings** page includes exact presets, risk limits, strategy
switches, universe/window/auto-bench/recovery controls, existing notification
filters, server diffs, version history and reviewed rollback. An administrator's
typed `RESET PAPER ACCOUNT` confirmation initiates a durable reset: entries are
blocked, ordinary risk-approved closes flatten supported positions, clean
reconciliation precedes archival and reference rebasing, and a new snapshot
starts a separate validation clock. Cash is unchanged; limits, strategy benches
and the kill switch are not loosened. Resume is a separate human action.

Uncertain submissions are reconciled rather than blindly resent. A failed reset
persists its stage, audits/notifies the failure and keeps entries blocked.
Retry after archival finishes the same run rather than creating another.
Financial reads, reports, strategy samples and validation evidence are scoped by
run IDs, including same-timestamp reset boundaries. Archived evidence is retained.
Lossy downgrade of overlapping same-date reports is explicitly refused.

### Verification and limits

Focused cases exercise real-worker next-tick reload, resource/key retention,
profile ceilings, invalid input, authorization/live refusal, rollback replacement,
same-timestamp reset/idempotency and subsequent entries, separate validation
days/trades, recovery after archival failure, kill-switch/stop preservation,
disabled-strategy policy exits and populated migration round trips.

| Check | Actual result |
|---|---|
| Full backend, SQLite | **1,157 passed, 14 skipped** |
| Full backend, isolated PostgreSQL 16 + Redis 7 | **1,167 passed, 4 skipped** |
| Final populated/empty migration round trips, downgrade refusal and three Compose worker renders | **6 passed on each database** |
| Frontend Vitest / TypeScript / production build | **44 passed** / clean / passed |
| Ruff check/format and diff checks | clean |

The full runs included the clean and combined-chaos 60-session worker acceptance
cases and **52 new backend cases** relative to PR 5, with no warnings. One further
lossy-downgrade regression and expanded populated-ledger assertions were added
afterward and passed in the final six-case checks on both databases: **53 new
backend cases total**, plus **7 new frontend cases**. The full runs lacked the
Compose plugin environment and skipped its three renders; those passed in both
final checks with the installed plugin. Remaining SQLite skips need PostgreSQL/
Redis or shellcheck; PostgreSQL's remaining skip is unavailable shellcheck.

Broker stop cancellation and closing submission are not atomic. A broker failure
between them can leave an unprotected position; the request stays unfinished and
emits a critical notification. Externally opened fractional/short positions must
be resolved at the paper broker before retry. Neither limitation is reported as
successful reset/recovery. Review stored overlays before deploying stricter YAML
ceilings: incompatible persisted settings fail closed rather than silently
discarding the operator's version.

Connection/account switching is not part of this editor. Safe vault-backed
connection changes, including separation of pre-tracking legacy report namespace
zero across broker changes, must be implemented in the setup layer. Do not
repoint an existing history at another broker/account as a substitute.

PRs **8–13** remain: setup wizard,
home/SSE and remaining dashboard UX, digests/webhooks, model lifecycle and
operations. Hosted CI, browser wizard acceptance, deployed host/SMTP delivery,
real Alpaca orders and setup-under-ten-minutes remain unverified. There are still
**0 verified real paper trades**.

### Browser security and recovery (delivery layer 7)

The browser now receives only account metadata, never a JWT. Host-only,
`Secure`, httpOnly, `SameSite=Strict` session cookies carry authentication;
mutations require an HMAC session-bound CSRF header and browser login requires
the public same origin. Reload restores a server-verified session. Password/MFA
changes renew browser cookies; sign-out revokes all sessions and reports
connectivity failure honestly. Explicit bearer clients remain supported.
Migration 0020 adds hashed, user-bound 96-bit recovery codes and revokes older
tokens; downgrading does not undo that revocation.

API-wide atomic fixed-window limits cover client IPs and authenticated users.
On cache outage a logged/header-marked, stricter **per-process aggregate** budget
keeps authentication and emergency controls available, with independent bounded
kill-switch activation quotas. It is not a shared replica budget or a worker-lock
fallback. TOTP enrollment generates ten codes once; password-verified recovery
consumes one atomically, rotation invalidates old codes, and disable/admin reset
remove hashes. Failed MFA credential changes audit and lock after ten attempts.

Full backend suites passed: **1,183 passed, 11 skipped on SQLite** and
**1,193 passed, 1 skipped on PostgreSQL 16/Redis 7**. Both included the clean
and combined-chaos 60-session replays and Compose renders. SQLite skips need
PostgreSQL/Redis or shellcheck; PostgreSQL's sole skip is unavailable shellcheck.
This layer adds **22 backend cases** and **6 frontend cases**. After the full
runs, session restoration was extended to repair an altered/missing CSRF cookie;
the final **47-case authentication selection passed on each database**.

The PostgreSQL/Redis API, security, architecture and migration selection passed
**217 cases**, including concurrent one-use recovery, populated schema
down/up/ORM matching, password-pending browser sessions and token revocation.
Frontend **50 tests**, TypeScript and the production build passed. Chromium
checks through the actual Next proxy verified loopback login/reload/sign-out,
and production-build HTTPS login/reload/CSRF refusal/sign-out with an **owned,
self-signed test proxy and an explicit certificate exception**, not deployed
certificate trust. Browser storage stayed empty and JavaScript could not read
the authentication cookie. Disposable services were stopped afterward.

Local `pip-audit --skip-editable --progress-spinner off` found no known
vulnerabilities (only this local editable project excluded); `npm audit
--audit-level=high` reported zero vulnerabilities. CI now runs both, and weekly
Dependabot covers pip/npm/actions. Hosted CI and external penetration testing
are not claimed. S3-S6 status is updated in SECURITY_REVIEW.md; setup/MFA
enrollment UI, broader dashboard work and the remaining delivery layers are
still pending. No new code changes the live gate or risk engine.

### Resumable paper setup (delivery layer 8)

Migrations 0021-0024 and regressions now cover broker-separated report
namespaces, vault-backed platform credentials and resumable, audited non-secret
setup progress. Unattributed legacy reports remain preserved rather than being
assigned to whichever account connects next. Credential writes can join an
outer activation transaction and retain monotonically increasing tombstones.
Immutable paper runtime bundles hot-load broker/provider/e-mail connections;
stale bundles are refused before broker reads and before submission, even if
they already obtained a sealed risk approval. Paper operation locks renew
and fail closed when ownership is lost; context-local ownership prevents one
overlapping request from borrowing another request's lease.

An unconfigured paper worker now waits without inventing a simulated account.
A real threaded worker/loopback-health test verifies healthy waiting and
subsequent adoption/reconciliation of a saved persistent simulator connection
without restarting. Incomplete setup blocks entries and Resume while existing
broker stops still execute. Standalone replay explicitly initializes its own
synthetic setup; production has no bypass flag. Read-only paper validation is
tested against mocked HTTP, including live-mode/live-key refusal and refusal
to cancel existing orders or positions.

Verified activation requires typed human consent, a renewed operation lease,
flat old/new paper accounts and exact credential/run versions. The credential
write, account fingerprint, archived run, explicit new baseline and progress
reset commit together. Ordinary reconciliation rejects an unexpected verified
account before recording equity. Start checks actual password/MFA policy,
providers, strategies, credentials/config hash, run identity, completed choices
and a fresh clean flat reconciliation with an active, unblocked, positive-equity
account; completion and resume are atomic.
All new mutation paths refuse live mode. The live gate and risk engine remain
unchanged.

The eight-step `/setup` wizard now performs password change, authenticator
enrollment and recovery-code acknowledgement, read-only paper connection with
equity, optional provider/e-mail storage and delivery test, reviewed profiles
and strategy diffs, and actual Start. Fresh admins are redirected to it; progress
resumes after reload. Secrets/codes stay in component memory. Loading and
conflict states do not manufacture readiness or overwrite partially loaded
strategy settings. The wizard uses existing responsive light/dark dashboard
tokens; the requested `frontend-design` skill was unavailable, not silently
substituted. No charts were added.

The full SQLite suite passed **1,263 tests, 11 skipped** and the full
PostgreSQL/Redis suite **1,273 tests, 1 skipped** (shellcheck unavailable).
These include both
60-session clean/combined-chaos replay acceptance cases, which require nonzero
orders and closed trades, complete jobs, no duplicate/unprotected orders and
settled reconciliation. The foundation selection passed **199 tests on each
database**. After reproducing and fixing Start accepting a newly blocked account,
the final setup/API/architecture selection passed **71 on each database**,
including two new regressions beyond those full-suite counts. Frontend:
**61 tests**, TypeScript and production build passed; Ruff/format and diff
checks passed.

A local production-build browser walkthrough at **375 x 812** completed fresh
admin sign-in, password, mandatory MFA, ten recovery codes, typed persistent
simulator connection with $100,000 equity, reload/resume, reviewed settings and
Start. It confirmed paper/running status, no browser token storage, httpOnly
session visibility, sampled steps without horizontal overflow, and no console
errors on final Home navigation. This used synthetic local data, not real
Alpaca/SMTP or deployed TLS; it is not a timed non-developer usability study.
The home control center, webhook configuration, remaining dashboard/lifecycle/
operations layers and hosted end-to-end CI are still pending. Still **0 verified
real paper trades**, with no profitability or deployed acceptance claim.

### Home control center and authenticated live updates (delivery layer 9)

The home page now shows paper state, reasoned pause/resume, the next scheduled
job, today's jobs with retries and genuinely missed slots, six run-scoped KPIs,
SPY comparison/drawdown and plain-language fills/operational alerts. The new
stored-only overview does not call brokers/providers or write records.
Account/fill evidence excludes archived, unattributed, other-broker and future
snapshots; operational warning/critical alerts are mode-wide. Simulator
practice never advances real paper validation. Missing benchmark baseline or
history stays missing; SPY bars must have been available at each snapshot.
Risk uses actual normalized protective-order states and remaining quantities,
not raw Alpaca statuses; cancelling/insufficient stops count conservatively
and uncertain submissions/unpriced totals never appear as zero.

Bounded, continuously authenticated SSE sends non-secret revisions, observes
session revocation and caps process-local connections. Refreshing views use
invalidations with polling fallback; static editors keep unsaved drafts.
Architecture tests forbid new trading/control paths. No schema change,
live-gate change or risk-engine modification was required.

Final focused backend selection: **108 passed on SQLite and 108 on
PostgreSQL/Redis**. Both **60-session clean and combined-chaos acceptance
replays passed** again on this layer (2 selected cases). Frontend:
**69 tests**, TypeScript and production build passed. Ruff/format and diff
checks passed. These are selected layer-9 results, not new full-suite counts.

A production-build loopback browser check at **375 x 812** used explicit
synthetic seeded trades, not real paper evidence. It reproduced gzip buffering
through Next's proxy, then verified the no-transform fix delivered a first
frame in **13 ms** with no gzip. An independent CSRF-protected pause appeared
through SSE; the real UI resumed with a reason. The chart/data table, stop-based
risk and trade explanation rendered without horizontal overflow, no tokens in
browser storage and no console errors on the final walkthrough. Polling
failure/reconnect behavior and static-draft preservation are unit-tested,
not claimed as a deployed outage drill. The requested `dataviz` skill was
unavailable; the existing accessible SVG chart was extended.

Remaining layers: other dashboard pages/UX and hosted end-to-end coverage,
digests/webhooks, opt-in model lifecycle, deployment/monitoring. Still **0
verified real paper trades**. No timed non-developer setup, real e-mail/webhook,
deployed TLS, profitability or hosted-CI acceptance is claimed here.

### Operator pages, safe controls and browser acceptance (delivery layer 10)

Added positions with recorded working-stop evidence, price-threshold mini charts,
run-scoped searchable journal/CSV and full scanner/signal/risk/order/fill/exit
chains. Added effective regime policy/history, all validation criteria, shared
leader/provider/reconciliation/data health, reports with explicit archive scope,
read-only audit filters, user invitations/unlock/reasoned role changes, reusable
encrypted connections and account MFA/recovery-code management. Strategy controls
show separate paper/simulator evidence and human-only bench restoration.
Settings and destructive controls use reviewed versions or typed confirmations.
Read models have architecture boundaries and do not call brokers or write records.
Concurrent administrator demotions retain an active admin and revoke changed-role
sessions. No schema, live-gate or sealed risk-approval change was needed.

Navigation, light/dark/device themes, term explanations, glossary and recovery
help work at phone width. Fixed a production-only near-flat chart tick loop and
a light-theme warning token below AA text contrast. Token contrast and chart
regressions are automated, not an external accessibility certification.

Focused backend results: **122 passed, 1 PostgreSQL-only skip on SQLite** and
**123 passed on PostgreSQL/Redis**, plus a related SQLite auth/security/setup/
regime selection of **54 passed** (selections overlap). The full suites completed after layer-10
publication: **1,293 passed, 15 skipped on SQLite** and **1,304 passed,
4 skipped on PostgreSQL/Redis**, including replay/chaos cases. The PostgreSQL
skips were three Compose-plugin checks and shellcheck unavailable in that
command's environment; SQLite additionally skipped backend-specific cases.
These counts apply to layer 10, not the later digest changes. Frontend: **78 tests**, TypeScript and
production build passed; Ruff/format and diff checks passed.

The production-build Playwright journey passed with **`--trace off`**: resumable
fresh setup, real sealed-risk simulated cycle and duplicate suppression, journal
and confirmed protection, pause/resume, actual invitations/role change/unlock,
strategy changes, all operator pages, 320/375px layouts, themes, typed kill-switch
deactivation review, secure cookies and no token storage or browser errors.
Advisory signal output and stored prices are explicit synthetic fixtures; the
risk engine, execution and reconciliation are real. CI now runs this harness,
but hosted execution is not yet verified.

Remaining layers: digests/webhooks, opt-in model lifecycle, deployment/monitoring
and final full-suite acceptance. Still **0 verified real paper trades**. No real
Alpaca/SMTP/webhook delivery, deployed TLS, timed non-developer setup, profitability
or external accessibility audit is claimed.

### Plain-language digests and routed webhooks (delivery layer 11)

Daily, weekly and monthly reports now explain entries/exits, linked scanner
ranks/scores, sealed risk decision references and levels, rejected checks,
observed account/SPY intervals, current recorded open risk, alerts/jobs and
the provisional next-session watchlist. Reports offers readable text and
exact JSON downloads. Full decision checks/orders remain in the journal;
compact report references avoid copying entire portfolios repeatedly.
Previews never freeze a future watchlist. Missing/synthetic benchmarks and
unreconstructable historical protection remain explicit. Operational alerts
are labeled separately from broker/run performance.

Setup/Connections supports vault-encrypted Slack, Discord, ntfy, Pushover and
generic JSON webhooks with expected-version replacement/removal and channel-specific
tests. Reviewed hot settings route individual events to e-mail/webhook.
Channels have independent failure circuits; partial delivery retains the
successful names and failed-channel reason. Delivery decisions are audited
with actor/reason; titles, body and nested details are redacted. Paper-run
digest keys cannot suppress a different run's digest. Webhooks refuse live,
redirects, proxies, private/metadata/mixed/translated DNS targets and pin
public addresses with the original TLS hostname; errors do not echo URLs or
remote response bodies.

Focused worker/trading/delivery/architecture selection: **144 passed on SQLite
and 144 on PostgreSQL/Redis**. The **two 60-session clean/combined-chaos replay cases passed**
with digest generation enabled. Frontend **82 tests**, TypeScript and
production build passed; the full production-browser setup/operator journey
passed with `--trace off`. No new full-suite count is claimed for this layer.
Layer-10 full-suite results are recorded above.

Transport tests verify payloads, fresh DNS pinning, unsafe destinations,
redirect/HTTP refusals, timeout secrecy and Pushover semantic rejection.
UI tests verify secret input clearing, channel-specific acceptance and
stale-download refusal. No real third-party webhook/SMTP acceptance or
hosted CI was verified. Still **0 verified real paper trades**. Remaining:
opt-in model lifecycle, deployment/monitoring and final full-suite acceptance.

### Opt-in advisory model lifecycle (delivery layer 12)

Default-off weekly paper research trains the configured 2/5/10-session suite
from fresh stored data after ingestion and reports. Versions remain challengers.
An independent default-off promotion opt-in requires a human-established champion,
persistent signing, real recognized market-provider provenance, passed calibrated
classification validation, matching training/comparison fingerprints, adequate
purged out-of-sample folds/rows, strictly better ECE and Brier score, sufficient
champion monitoring and no drift alerts. Approval and replacement share the
family-lock transaction; an audit failure rolls everything back. Regression,
synthetic, CSV and unknown-source models cannot be promoted automatically.

Reviewed hot settings expose the opt-ins and tighten-only improvement margin.
AI analysis offers evidence/history, reasoned manual paper decisions and one-click
expected-champion rollback. Every new write path refuses live/unknown mode.
Migration **0025** widens worker job kinds and refuses destructive evidence loss
on downgrade. Architecture tests prohibit the maintenance import closure from
reaching brokers, risk controls or execution authority.

Focused model/worker/settings/API/architecture selection: **209 passed on SQLite
and 209 on PostgreSQL/Redis**, including migration downgrade/upgrade/ORM checks,
live refusal before artifact access, evidence boundaries, transaction rollback,
stale review and holiday/DST/weekly-slot checks. Real purged computation trains
all **12 synthetic suite models** and confirms none is automatically promoted.
Invented registry-policy fixtures exercise a successful guarded state transition;
they are not real-market training or performance evidence.

Frontend: **86 tests**, TypeScript, production build and the production-browser
setup/operator journey with `--trace off` passed. No new full-suite result is
claimed here. Both **60-session clean and combined-chaos replay cases passed**
on this layer with model research left at its default off; the synthetic suite
test separately exercises opted-in training. Still **0 verified real paper trades**, no real-data model training
and no external delivery/hosted-CI acceptance. Deployment/monitoring and final
full-suite acceptance remain.

### Deployment, monitoring and final acceptance (delivery layer 13)

The NUC deployment path now accepts a safely waiting unconfigured paper worker,
refuses non-paper deployment, waits for worker health, and directs first use to
the browser wizard. Pre-deploy encrypted backups must pass an isolated restore
before builds. The checker can stream into an older backup image and verify an
actual downgraded pre-vault schema; child commands cannot consume the streamed
script and accidentally skip verification.

Production backups run at startup and nightly at **07:00 UTC**, with five-minute
failure retries, uniquely owned scratch-database restore checks, cleanup,
system audits and a last-success health marker. New automation refuses live
mode. A real read-only-root, capability-dropped, non-root backup container
encrypted and restored the database successfully, included a private simulated
account fixture and became healthy. Backend base-image user creation was checked
against the backup UID for private-file compatibility. These are isolated local checks, not a
deployed-host disaster-recovery drill.

Stored-only paper metrics cover effective state, exact fresh leader progress,
active-run jobs/orders, last completed cycle duration, daily symbol freshness,
broker suspension/circuit and reconciliation quality. Scrapes capture the
current hot runtime without mutating a shared collector; probe-error counters
remain monotonic. An architecture rule prevents the new projection from
reaching execution/risk authority. Private Grafana JSON and independent alerts
cover stalls, repeated failures, broker outages and incomplete scrapes without
guessing UTC market hours or requiring holiday silences.

| Final check | Verified result |
|---|---|
| Full backend, SQLite | **1,377 passed, 13 skipped**; skips require PostgreSQL row locks/roles/RLS, PostgreSQL backup tools or Redis |
| Full backend, PostgreSQL 16 + Redis 7 | **1,390 passed, 0 skipped** |
| Replay/chaos acceptance | Both full suites include the **two 60-session clean/combined-chaos cases**, with nonzero approved orders/closed trades, no duplicates/unprotected positions and settled reconciliation |
| Focused final PostgreSQL backup/metrics/autopilot selection | **33 passed**, including legacy-schema stdin bootstrap, wrong passphrase/failure cleanup, health marker and live refusal |
| Frontend Vitest / TypeScript / production build | **86 passed** / clean / passed |
| Production-browser setup/operator journey | **1 passed**, `--trace off`; isolated simulator, not Alpaca |
| Prometheus | Config and **15 alert rules** valid; rule fixtures for fresh holiday/setup and actual stalls/failures/outages passed |
| Docker/Compose and shell | Hardened backup-image smoke passed; all three worker stacks rendered; ShellCheck passed |
| Alembic | PostgreSQL ORM check clean at head **0025**; both full suites exercise migration round trips |
| Ruff / formatting / dependency audits | Clean; `pip-audit` found no known vulnerabilities (local editable project excluded); `npm audit` reported zero |

The first full runs exposed an outdated API assertion that omitted the new
model-maintenance job. It was corrected and **both complete suites were rerun
successfully**. The final layer adds five collected backend cases over layer 12;
frontend changes were already exercised in the earlier UI increments.
README, the browser daily routine, NUC provisioning/recovery and runbooks now
describe setup, Home, digests and reasoned recovery instead of routine CLI/YAML
operations. No schema change is introduced in this layer; head remains **0025**.

**External acceptance is still open:** no fresh deployed NUC/Tailscale/TLS run,
timed non-developer setup, real e-mail/webhook acceptance, off-site recovery/key
custody drill, external accessibility/security audit or hosted-CI execution is
claimed. GitHub reported no checks on the preceding layer at publication
preflight. SQL and the simulated-account file are not a cross-store atomic
snapshot; recovery requires clean reconciliation before resume. Weekly model
research was default off during replay and is separately tested on synthetic
data. There are still **0 verified real paper trades**, no real-data model
training and no evidence of profitability. The existing live gate and sealed
risk engine remain unchanged.
