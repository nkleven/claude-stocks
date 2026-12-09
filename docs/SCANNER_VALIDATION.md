# Scanner validation evidence

## Status and boundaries

The implementation is integrated and automatically tested, but **real-market
acceptance remains unverified**. No live-trading switch or independent risk
limit was changed. No brokerage order was submitted.

Persistence, API, worker and dashboard integration are exercised, not merely
proposed. This does not substitute for external provider validation.

## Automated evidence

- Original backend baseline: **906 passed, 10 skipped**.
- Final integrated backend regression: **983 passed, 10 skipped**.
  Infrastructure-dependent tests require
  PostgreSQL/Redis/pg_dump and are not represented as passing.
- Real-engine synthetic workflow and scanner API/worker tests: **51 passed**.
- AI registry/service tests including point-in-time production checks:
  **23 passed**.
- Frontend: **35 passed**; TypeScript check and Next.js production build passed,
  including `/scanner`.
- Ruff lint/format checks passed.
- SQLite migration 0012 upgrade, downgrade to 0011, re-upgrade and Alembic
  metadata consistency check passed.

Focused phase suites also cover provider pagination and account-eligibility
facts, missing/stale/invalid bars, causal indicators, all four strategy quality
gates, exact scoring categories, independent risk caps, configurable unknown
facts, earnings session counting, partial failures, recovery, immutable input
fingerprints/replay, and 1,000-symbol history loading in four bounded queries.

`tests/api/test_scanner_workflow.py` runs actual container wiring, provider
discovery and ingestion, indicator calculation, all four real strategy
evaluators, risk sizing, ranking, database persistence and the authenticated
candidate/detail contracts consumed by the dashboard. It verifies nonempty
qualified output, risk eligibility, replay, zero order records, and no duplicate
run/notification on an ordinary repeated request.

The scheduled test uses the real worker, ingestion, regime and scanner; its
trading stub has no brokerage interface. It verifies completed-session results,
reuse by a subsequent manual API request, no repeated analysis job, stale
status after the next completed session, and zero orders.

Frontend tests independently exercise rendering, sorting/filtering, history,
detail charts, scoring/risk/event limitations, missing data, partial/failed
runs, authentication role controls and manual requests. They use mocked HTTP
responses; no browser-to-live-provider result is claimed.

## Reproducibility

Deterministic fixtures have fixed timestamps, seeded or explicit OHLCV paths,
and provider names beginning `synthetic`. They are **not historical market
results**, recommendations or evidence of predictive performance.
Repeated fixtures/configuration produce identical ranking and scoring.
Explicit reruns preserve prior rows. Tampering fails archived-input verification.

Archived bars, listing/event decisions, configuration, regime and exact
strategy/model versions support auditability. Offline replay verifies input
hashes and recomputes technicals and objective scoring. It does not retrain
models, prove historical membership, or replace retention of signed artifacts.
Model walk-forward/calibration/random-state conventions remain in the existing
AI framework; no nondeterministic language model is called by scanning.

## External acceptance still required

Public Stooq and Yahoo historical-data retrieval attempts failed DNS resolution
in this environment. No substitute data was invented or mislabeled. Before
operational acceptance:

1. Run against licensed, independently checked historical bars, corporate-action
   adjustments and a documented historical listing universe. Check sampled
   indicators, event cutoffs and exact repeated-run results.
2. Exercise full US provider discovery/coverage, quotas, runtime and brokerage
   asset facts using configured credentials; confirm consolidated-vs-IEX volume.
3. Execute PostgreSQL/Redis-dependent integration tests and deployment migration/
   backup recovery with the actual infrastructure.
4. Validate and promote real-data 2/5/10-session models through the existing
   registry, then monitor out-of-sample calibration/outcomes. Missing models
   currently remain unavailable. No prediction accuracy or profitability claim
   is supported by synthetic fixtures.
5. Verify configured event-feed coverage, actual SMTP delivery and a real browser
   session against the deployed authenticated API.

The separate execution-side paper bridge now permits next-session candidate
selection with independent sealed risk approvals. Its automated synthetic
scanner-to-order evidence is not external data/operational acceptance or
production/live-trading approval. Scanner code itself still cannot place orders.
