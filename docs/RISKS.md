# Technical and Financial Risk Register

This register lists what can go wrong, how the design mitigates it, and what
remains. It is reviewed at the end of every phase.

## Financial risks

| # | Risk | Mitigation | Residual |
|---|---|---|---|
| F1 | Strategies lose money; past performance does not predict future results | Risk engine caps loss per trade (0.5% equity default), daily loss and drawdown halts; paper-first; no profit claims anywhere | **High and irreducible.** Any strategy can lose money. |
| F2 | Overfitting / data snooping: a backtest looks good only on the data it was tuned on | Walk-forward and out-of-sample testing, rejection rules, limited parameter search, record of every backtest run (so multiple-testing is visible) | Medium: selecting among many strategies still inflates results |
| F3 | Look-ahead bias (using information not available at decision time) | `available_at` on all data, `as_of` filtered reads, next-bar fills, injectable clock, causality tests | Low–medium: provider revisions to historical data can still leak |
| F4 | Survivorship bias (testing only on today's survivors) | Delisted instruments retained; dated universe membership | Medium until a historical-constituents source is connected |
| F5 | Unrealistic execution assumptions (fills at close, no costs) | Spread, slippage, commission models; stop fills at worse of stop/open on gaps; volume participation caps | Medium: real fills in fast markets can be worse |
| F6 | Gap risk: price jumps past the stop overnight or on news | Stops at broker (bracket orders); position caps; earnings-date awareness (Phase 5) | Loss per trade can exceed the 0.5% budget on gaps |
| F7 | Correlated positions behave as one large bet | Correlated-exposure limit, sector concentration limit | Correlations rise in crises |
| F8 | Model confidence misread as probability of profit | Scores labelled uncalibrated unless calibrated; calibration metrics shown | Low |
| F9 | Regime change: a model trained on one market regime fails in another | Drift monitoring, rolling evaluation, champion/challenger, manual promotion | Medium |
| F10 | Accidental live trading | Paper default; live requires env flag + typed phrase + admin authorization + track record; separate credentials | Low |
| F11 | Runaway trading loop (repeated orders) | Idempotent client order ids, duplicate-order check, max orders per day, kill switch, reconciliation halts | Low |
| F12 | Liquidity: orders too large for the stock's volume | Minimum average dollar volume filter, participation cap in sizing | Low for large caps |
| F13 | Regulatory: pattern-day-trader rules, wash sales, short-sale restrictions | PDT awareness in risk engine for accounts < $25k (Phase 4/6); long-only initially; user responsible for tax treatment | Medium; this software is not legal or tax advice |
| F14 | Signals read as recommendations and acted on manually, or default strategy parameters assumed to work | Signals are stored and labelled as proposals with explicit reasons and *uncalibrated* confidence; docs state no strategy is known to be profitable; tests verify behaviour on synthetic paths only; Phase 3 backtests with out-of-sample rejection before any paper use | Medium: users can still act on any signal outside the system |

## Technical risks

| # | Risk | Mitigation | Residual |
|---|---|---|---|
| T1 | Bad data from a provider (spikes, missing bars, wrong adjustments) | Validation on ingest, gap detection, cross-provider checks (future), warnings on large moves | Medium |
| T2 | Stale data treated as current | Feed-type tagging; quote age checks; trading blocked on stale/delayed data | Low |
| T3 | Provider outages / rate limits | Retries with backoff, `Retry-After`, token-bucket limits, circuit breaker, provider health reporting, notifications | Low–medium |
| T4 | Broker outage while positions are open | Protective stops held at the broker; reconciliation on reconnect; alerts | Medium |
| T5 | Local state diverges from broker state | Broker is source of truth for positions; reconciliation halts trading on mismatch | Low |
| T6 | Duplicate processes submit duplicate orders | Single active worker via Redis leader lock; idempotency keys at broker | Low |
| T7 | Clock / timezone errors (DST, early closes) | UTC everywhere; calendar tests across DST and early closes; injectable clock | Low |
| T8 | Calendar drift: unscheduled closures (national mourning, disasters) not in rules | Special-closure list in code; broker clock cross-check before trading (Phase 6); provider market-status check | Must be maintained manually |
| T9 | Secret leakage (keys in logs, repo, responses) | `SecretStr`, redaction filter, header auth, `.env` git-ignored, tests asserting no leakage | Low |
| T10 | Unauthorized access to the API | JWT auth, RBAC, short token lifetimes, audit; rate limiting and TLS termination in Phase 8 | Medium until Phase 8 |
| T11 | Data loss | PostgreSQL as system of record; backups (Phase 8); idempotent re-ingestion | Medium until backups automated |
| T12 | Dependency drift (pandas/NumPy major versions) | Version ranges in `pyproject.toml`, CI, lockfile in Docker builds | Low |
| T13 | ML leakage via feature engineering | Purged/embargoed CV, leakage tests, feature timestamps | Medium |
| T14 | Free-tier data limits make some features unusable (e.g. Alpha Vantage 25 req/day; Finnhub candles premium) | Provider routing per capability; documented plan requirements | Depends on user's subscriptions |

## Known limitations at this stage

- This environment cannot reach data providers or brokers (network policy),
  so provider integrations are verified against mocked HTTP responses that
  follow each provider's documented format. They must be verified with real
  credentials before use (`docs/DATA_PROVIDERS.md`, "Verifying a provider").
- No historical index-constituents source is connected; backtests on a
  static universe will carry survivorship bias and will be labelled so.
