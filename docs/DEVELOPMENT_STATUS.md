# Development Status and Readiness Assessment

Assessment date: 2026-12-07. This is the Phase 15 readiness assessment. It is
based on the code and on tests run in this environment. A feature is called
*implemented* only when its code exists **and** a test exercises it. Anything
that depends on an outside system this environment cannot reach is called
*unverified*.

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
| 12 Security | TOTP MFA (required for admins in staging and production); token revocation; encrypted credential vault; least-privilege DB role; secret scan; SECURITY_REVIEW.md | Open: JWT in browser storage, API-wide rate limiting, MFA recovery codes, dependency scanning, penetration test |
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
| Security (§12) | See SECURITY_REVIEW.md. Findings S3–S6 and S8 are open |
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
3. Close security findings S3 (cookie sessions), S4 (API rate limits) and S6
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
