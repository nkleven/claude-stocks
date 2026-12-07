# Development Gap Analysis

Audit date: 2026-12-07. Audited commit: `e7adbaa` (branch `main` at the start of
the continuation project). Method: read every backend package, the database
models and migrations, the frontend, Docker/CI configuration and all existing
documents; ran every test suite. Nothing below is taken from the existing
documents without checking the code.

## 1. Test baseline (before any change)

| Suite | Result |
|---|---|
| `pytest` on SQLite | **750 passed, 7 skipped** (skips need PostgreSQL+pg_dump or Redis) |
| `pytest` on PostgreSQL 16 + Redis 7 (local services started for the audit) | not run at audit time; current results in [DEVELOPMENT_STATUS.md](DEVELOPMENT_STATUS.md) |
| Frontend `vitest` | 25 passed (5 files) |
| Frontend `tsc --noEmit` | clean |

## 2. Completion matrix — original eight phases

"Verified" means: code exists **and** automated tests exercise it. No phase has
been verified against real market data or a real brokerage account: the
build environment cannot reach the provider APIs and no keys exist. This
applies to every row.

| # | Original phase | Claimed | Verified status | Notes |
|---|---|---|---|---|
| 1 | Infrastructure, DB, config, market data | done | **Complete (code + tests)**; providers **unverified live** | Calendar, validation, point-in-time storage, ingestion, auth/RBAC all tested. Provider clients tested only against mocked payloads. |
| 2 | Indicators and strategies | done | **Complete** | 7 strategies, causality tests. No pullback-continuation strategy (new spec). |
| 3 | Backtesting | done | **Complete for its scope** | Next-open fills, gaps, costs, walk-forward, provenance. Missing vs new spec: trailing stops, time exits, trend/regime exits, earnings handling, point-in-time universe source, delisted data source. |
| 4 | Risk and sizing | done | **Complete for its scope** | 21 checks, sealed approvals, gateway, kill switch, halts. Missing vs new spec: aggregate open-risk limit (`MAX_PORTFOLIO_RISK`), sector concentration, cancellation of pending entries on a halt, emergency position policy. Limits differ from the new spec values. |
| 5 | AI prediction and sentiment | done | **Partial vs new spec** | Generic target × horizon registry with calibration, purged walk-forward, approval/rollback. scikit-learn HistGBM, not XGBoost. No expected-return or adverse-move targets, no multi-horizon combined forecast, model outputs **not consumed** by strategies or ranking. |
| 6 | Paper trading and brokerage | done | **Complete for its scope (mocked broker)** | Alpaca adapter, simulated broker, idempotent client order IDs, reconciliation, leader lock, live gate. Alpaca paper API never reached from this environment. |
| 7 | Dashboard and notifications | done | **Partial vs new spec** | 6 pages (overview, AI, activity, strategies, risk, config). No scanner, stock-analysis, regime, monitoring or audit pages. E-mail only. |
| 8 | Optimization, security, monitoring, deployment | done | **Partial** | Throttling, metrics, backups, CSP, prod compose. No MFA, no token revocation, no tenant model, no cloud deployment material. |

## 3. Classification

### 3.1 Fully implemented (code and tests)
- NYSE calendar, data validation, point-in-time `available_at` storage and the
  `MarketContext` look-ahead guard (tested by mutation checks).
- Deterministic risk engine (pure function), sealed approvals, single broker
  gateway, architecture tests that forbid strategy/AI → broker paths.
- Kill switch, automatic daily-loss and drawdown halts with admin-only reset.
- Backtester with next-open execution, overnight-gap stop fills, cost model,
  benchmarks, walk-forward rejection rules, provenance on every figure.
- ML registry: candidate → approved → production, champion/challenger,
  signed artifacts, calibration, leakage alarms, rollback.
- Execution: idempotent `client_order_id`, bracket orders, reconciliation with
  the broker as the authority, unknown-order grace handling, PDT guard,
  crash/restart without duplicates, live gate with paper track-record minimums.
- Audit log, notifications with de-duplication, Prometheus metrics, backups.

### 3.2 Partially implemented
- AI: framework present; XGBoost, return/adverse-move targets, 2/5/10 suite
  and consumption by the trading pipeline missing.
- Universe: static 20-symbol list; `universe_memberships` and
  `instruments.delisted_date` exist but nothing populates them point-in-time.
- Exits: stop/target brackets and strategy SELL signals only.
- Paper validation: live gate counts trading days (60) and trades (50); no
  expectancy, drawdown, reconciliation or open-issue criteria; no report.
- Dashboard: see matrix.
- Security: no MFA, single-tenant.

### 3.3 Missing
- Market regime engine (only the word "regime" in a feature comment).
- Stock scanner/eligibility screen and ranked top-20 opportunities with
  persistence.
- Pullback continuation strategy.
- Trailing-stop, time-based, trend-invalidation, regime and earnings exits.
- Portfolio open-risk limit and sector concentration limit.
- Emergency procedure step "cancel pending entry orders" on a halt.
- Prediction outcome tracking, calibration drift, feature drift (PSI).
- Organizations/tenants, per-tenant broker connections, encrypted broker
  credentials, PostgreSQL RLS.
- Azure deployment plan, staging/production environment configurations.
- Documents: DEVELOPMENT_STATUS, RISK_POLICY, RUNBOOK (exists as RUNBOOKS),
  PAPER_TRADING_VALIDATION, SAAS_READINESS, SECURITY_REVIEW.

### 3.4 Exists but untested
- Real provider HTTP contracts (Alpaca, Polygon, Finnhub, Alpha Vantage, SEC
  EDGAR) and the Alpaca paper broker: tested only against mocks.
- Production compose stack end to end (TLS issuance, Alertmanager delivery).
- SMTP and Sentry delivery.
- Kubernetes: not provided.

## 4. Security weaknesses
1. **No MFA** for administrator accounts that can reset halts, promote models
   and authorize live trading. *(addressed in Phase 12 work, see status)*
2. **JWTs cannot be revoked** individually before expiry (60 min default).
3. **Single tenant**: all data is global; `risk_state` is one row. Any future
   multi-user deployment would leak data across users without a tenant model.
4. Broker credentials exist only as environment variables — acceptable for a
   single operator, unusable per customer. No encrypted per-tenant store.
5. Test database user in local runs is a superuser, which would bypass RLS;
   RLS tests must use a non-superuser role.
6. No secret-scanning step in CI.

## 5. Architectural problems
1. Model predictions are produced but never used by any decision path, so the
   "AI" of the trading loop is currently rule-based strategies only.
2. Exit management lives in two places (bracket legs at the broker, strategy
   SELL signals) with no position-level policy object shared by backtest and
   live.
3. Global singletons (risk state, leader lock) assume one account per
   deployment; the SaaS path needs an account/portfolio key on these.
4. Universe is configuration, not data, which blocks point-in-time membership.

## 6. Trading risks
1. **No strategy has been evaluated on real data.** All backtests and model
   results to date are synthetic. No edge is known to exist.
2. Survivorship bias in any backtest over the static universe.
3. Cost model is uncalibrated against real fills.
4. Halts did not cancel resting entry orders (a GTC bracket entry could fill
   after a halt).
5. No aggregate risk cap: 10 positions × 0.5 % = 5 % open risk at the old
   defaults, above the new 2 % `MAX_PORTFOLIO_RISK`.
6. Positions can be correlated by sector without a limit.
7. Earnings events can gap through stops; no pre-earnings policy existed.

## 7. Unconfigured external dependencies
Alpaca (data + broker), Polygon, Finnhub, Alpha Vantage, SEC EDGAR user agent,
SMTP server, Sentry DSN, Docker Hub pulls (rate-limited here), a
historical-constituents/delisted-securities data source, an earnings-calendar
source with confirmed dates, a market-cap source, Azure subscription.

## 8. Implementation sequence (based on the code, not the plan)

Work reuses existing modules; nothing working is rewritten.

| Order | Phase (new numbering) | Work | Builds on |
|---|---|---|---|
| 1 | 8 | XGBoost estimator; `forward_return` and `adverse_move` targets; 2/5/10 horizon forecast combiner; regime engine with exposure policy | `backend/ai/estimators.py`, `labels.py`, `training.py` |
| 2 | 9 | Eligibility screen + ranked scanner (persisted); pullback strategy; exit policy (trailing, time, trend, regime, earnings) in the backtester | strategies, backtester |
| 3 | 10 | Spec risk limits; `portfolio_risk` and `sector_concentration` checks; halt → cancel pending entries; emergency position policy | risk engine, trading service |
| 4 | 11 | Paper-validation evaluator and report, separated result categories | live gate, journal |
| 5 | 12 | TOTP MFA; encrypted credential vault; security review | auth |
| 6 | 13 | Azure deployment plan and environment configs | docker |
| 7 | 14 | Organizations, memberships, broker connections, RLS policies | database |
| 8 | 15 | Readiness assessment | all |

Progress against this sequence is tracked in
[DEVELOPMENT_STATUS.md](DEVELOPMENT_STATUS.md).
