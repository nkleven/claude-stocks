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
| G/H: intelligence | Forecast suite, model registry, regime engine, stored events | Versioned forecasts, explicit unavailable analytical summary, earnings warnings and point-in-time event snapshots |
| I: persistence/API | SQLAlchemy, Alembic, existing role dependencies | Complete evaluations, immutable input/config/risk snapshots, run leases and reruns, paginated history/config/status/candidates |
| J: dashboard | Shell, authenticated API client, UI components | Dedicated scanner page, detail chart, sortable/filterable table and history |
| K: operations | Worker leader lock, ingestion retries, EventSink, email | Analysis-only daily/manual workflows, completeness propagation, deduplicated completion/failure notifications |
| L: validation | pytest, deterministic fixtures, Vitest, TypeScript, Ruff | Phase-focused tests, full regression, migration checks and real historical-data checks when available |

## Provider limitations

The original Alpaca adapter serves bars, quotes and news, not listing discovery
or earnings. Polygon metadata alone does not prove account tradability.
Unknown spread, listing, tradability and event information must be explicitly
flagged or rejected according to configuration. IEX data is single-venue data,
not consolidated US volume. A local stored universe is not a full-market scan.
Historical membership and historical tradability must not be inferred from
today's asset directory. Missing validated models produce null predictions,
not invented returns or an invented AI summary.

Implementation and validation evidence is maintained in SCANNER_VALIDATION.md.
