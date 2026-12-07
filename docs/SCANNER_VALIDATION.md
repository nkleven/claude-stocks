# Scanner validation evidence

## Status: incomplete and blocked

This branch is work in progress, not the completed daily scanner milestone.
Do not deploy it or rely on its candidate output. No live-trading switch or
independent risk limit has been changed. No brokerage order was submitted.

## Evidence obtained

- Original backend baseline: **906 passed, 10 skipped**. Skipped tests require
  PostgreSQL or Redis infrastructure.
- Original frontend baseline: **25 passed**, TypeScript checking passed.
- Focused screening, indicator, strategy, objective scoring and risk-preview
  phase: **217 passed** before persistence integration.
- Independent provider/universe/ingestion contribution: **51 passed**; its Ruff
  checks and formatting passed. The application container does not yet wire
  the new universe service into the scanner.
- Integrated persistence check initially exposed a migration constraint-name
  error and expected architecture/legacy-fixture changes. These were addressed.
- The next persistence check exposed pandas timestamp JSON serialization.
  Conversion was changed to the existing `json_document` helper.
- **The required integration-test rerun was denied by Assisted Permissions.**
  It was not retried through another command, tool or agent.
- Python syntax compilation of the modified scanner, configuration and models
  passed after that correction. Syntax checking does not prove behavior.
- Ruff checks and formatting of the parent-owned scanner changes passed.
- Independent dashboard contribution: **10 scanner tests passed**, **35 total
  frontend tests passed**, TypeScript checking and production build passed.
  The page displays an explicit work-in-progress/backend-integration warning;
  mocked frontend contracts do not prove the actual API integration works.

## Remaining acceptance work

Revalidate persistence, migration upgrade/downgrade and concurrency; integrate
universe preparation in the application container; complete scanner API and
worker completeness propagation; verify dashboard against the real API;
implement and verify notification/ranking-change handling; run full regression.
The provider and frontend contributions have independent validation evidence
reported in the pull request where available.

No historical real-market fixture has been independently validated for this
milestone. Deterministic generated fixtures are labeled synthetic, not historical
market evidence. There is no validated AI narrative generator configured; the
scanner explicitly reports that summary capability unavailable.

Reproducibility requires the stored completed daily input bars, listing and
event facts, exact scanner/trading configuration, strategy versions/parameter
hashes, regime snapshot, and exact signed model artifacts. The new evaluation
records retain inputs and diagnostics, but end-to-end replay has not yet been
verified. Today's listing metadata cannot reconstruct a historical universe.
