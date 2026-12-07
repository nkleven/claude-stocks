# Technical and Financial Risk Register

This register lists what can go wrong, how the design mitigates it, and what
remains. It is reviewed at the end of every phase.

## Financial risks

| # | Risk | Mitigation | Residual |
|---|---|---|---|
| F1 | Strategies lose money; past performance does not predict future results | Implemented (Phase 4): risk engine caps the loss per trade at the stop (0.5% of equity by default), halts new positions at the daily-loss and drawdown limits until an admin resets; paper-first; no profit claims anywhere | **High and irreducible.** Any strategy can lose money. |
| F2 | Overfitting / data snooping: a backtest looks good only on the data it was tuned on | Implemented (Phase 3): walk-forward with parameters chosen on training windows only, out-of-sample rejection rules (trade count, Sharpe floor, Sharpe degradation vs in-sample, drawdown), grid size capped at 24, `trials` recorded, every backtest run stored and audited | Medium: repeated research on the same history, and selecting among many strategies, still inflate results; `trials` counts only one run |
| F3 | Look-ahead bias (using information not available at decision time) | `available_at` on all data, `as_of` filtered reads, next-bar fills, injectable clock, causality tests | Low–medium: provider revisions to historical data can still leak |
| F4 | Survivorship bias (testing only on today's survivors) | Delisted instruments retained; dated universe membership; every backtest states the bias in its assumptions | Medium until a historical-constituents source is connected: backtests use a static list of current symbols |
| F5 | Unrealistic execution assumptions (fills at close, no costs) | Implemented (Phase 3): next-open fills; half-spread, slippage, square-root impact and commission; stops fill at the open on gaps; targets need the high to exceed them by the half-spread and get no gap improvement; stop assumed first when a bar touches both; ADV participation cap; known-answer cost tests | Medium: the default costs are uncalibrated estimates until compared with paper fills; real fills in fast markets can be worse |
| F6 | Gap risk: price jumps past the stop overnight or on news | Stops at broker (bracket orders); position caps; earnings-date awareness (Phase 5) | Loss per trade can exceed the 0.5% budget on gaps |
| F7 | Correlated positions behave as one large bet | Implemented (Phase 4): correlated-exposure limit over rolling daily-return correlation, with unmeasurable correlation counted as correlated. Not implemented: a sector concentration limit | Correlations rise in crises, faster than a 60-day window shows |
| F8 | Model confidence misread as probability of profit | Implemented (Phase 5): classifier outputs are calibrated on held-out data or labelled "uncalibrated score" (and cannot be approved); ECE and reliability tables reported; every prediction states what it estimates, carries a disclaimer and warnings (not approved, synthetic, stale) | Low–medium: a calibrated probability of direction is still not a probability of profit after costs |
| F9 | Regime change: a model trained on one market regime fails in another | Implemented (Phase 5): walk-forward evaluation across folds with a fold-consistency check, champion/challenger comparison on identical data, manual promotion, one-step rollback, stale-prediction flag. Not implemented: live drift monitoring | Medium |
| F10 | Accidental live trading | Paper default; live requires env flag + typed phrase + admin authorization + track record; separate credentials | Low |
| F11 | Runaway trading loop (repeated orders) | Implemented (Phase 4): duplicate-order check (key, pending order, open position), max orders per day, kill switch, sealed single-use approvals with expiry. Phase 6: persisted idempotent client order ids, reconciliation halts | Low–medium until Phase 6 persists submitted orders (gateway memory is per process) |
| F12 | Liquidity: orders too large for the stock's volume | Minimum average dollar volume filter, participation cap in sizing | Low for large caps |
| F13 | Regulatory: pattern-day-trader rules, wash sales, short-sale restrictions | Not implemented yet: PDT awareness for accounts < $25k (Phase 6); short selling disabled by default and blocked by the risk engine; long-only initially; user responsible for tax treatment | Medium; this software is not legal or tax advice |
| F14 | Signals read as recommendations and acted on manually, or default strategy parameters assumed to work | Signals are stored and labelled as proposals with explicit reasons and *uncalibrated* confidence; docs state no strategy is known to be profitable; tests verify behaviour on synthetic paths only; walk-forward rejection rules available before any paper use | Medium: users can still act on any signal outside the system |
| F15 | Backtest figures quoted without their context, or synthetic-data results mistaken for market results | Every stored result and every API/CLI output carries the data range, provider counts, a fingerprint of the bars used, the cost model and the assumptions; results on synthetic data lead with a warning; `list` in the CLI shows no figures | Low–medium: the synthetic flag relies on provider labels, so a CSV import is trusted as labelled |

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
| T10 | Unauthorized access to the API | JWT auth, RBAC, short token lifetimes, audit; login throttling per address and username; TLS (Caddy) with only the dashboard published in production | Low–medium: no MFA; tokens live up to `ACCESS_TOKEN_MINUTES` and cannot be revoked individually (rotate `JWT_SECRET` to revoke all) |
| T11 | Data loss | PostgreSQL as system of record; scheduled, checksummed, optionally encrypted backups with a tested restore; idempotent re-ingestion | Medium: backups stay on the host unless the operator copies them off it; restore loses everything after the last backup |
| T12 | Dependency drift (pandas/NumPy major versions) | Version ranges in `pyproject.toml`, CI, lockfile in Docker builds | Low |
| T13 | ML leakage via feature engineering | Implemented (Phase 5): bars cut at `as_of` before features are computed; fixed-window features; next-open labels with recorded label-end times; purged and embargoed walk-forward folds and calibration holdout; shuffled-future, timestamp-shift, shuffled-label and shifted-feature tests; AUC above 0.75 fails validation as suspected leakage | Low–medium: provider revisions of historical bars and the news `available_at` (ingestion time for old articles is unknown, the published time is used) can still leak |
| T17 | Model artifacts run code when loaded (pickle) | Implemented (Phase 5): artifacts are only unpickled after an HMAC-SHA256 signature keyed by `MODEL_SIGNING_KEY` and the SHA-256 verify; production refuses to start without the key; other scikit-learn major.minor versions are refused | Anyone holding `MODEL_SIGNING_KEY` and database write access can plant code; protect the key like a password |
| T18 | Model risk: an overfit model is promoted, or repeated training until one passes (data snooping) | Implemented (Phase 5): validation gate (beats baseline out of sample, in most folds, plausible AUC, calibration error, real data), admin approval and promotion with reason and typed confirmation, database constraints, every trained model kept in the registry and audited | Medium: the gate cannot see how many variations were tried; review the registry before approving |
| T19 | Text signals misread (sarcasm, context, mislabelled headlines) | Lexicon scores carry the words that produced them; event rules store the matched text and a confidence below 1 for headlines; docs call both crude filters | Medium: keyword methods will be wrong on some stories |
| T20 | Filing timestamps: EDGAR `acceptanceDateTime` is labelled UTC but matches Eastern clock time on EDGAR indexes | Read as US/Eastern, which is never earlier than the true time under either reading (conservative for point-in-time use) | Filings can appear available up to 5 hours later than they were |
| T22 | Concurrent model training oversubscribes the CPU (OpenMP spin-waiting): two concurrent gradient-boosting fits on 4 cores slowed down more than 20-fold | Implemented (Phase 5): fits are serialized within a process; docs tell operators to set `OMP_NUM_THREADS` when several processes train | Medium until training moves to the single Phase 6 worker |
| T21 | SEC fair-access violations (missing User-Agent, too many requests) block the client | Client refuses to start without `SEC_EDGAR_USER_AGENT` (validated as name + e-mail); token-bucket limit at 5 req/s (configurable, capped at the SEC's 10) with retries and backoff | Low |
| T14 | Free-tier data limits make some features unusable (e.g. Alpha Vantage 25 req/day; Finnhub candles premium) | Provider routing per capability; documented plan requirements | Depends on user's subscriptions |
| T15 | An order path that skips the risk engine (new code calling a broker directly, a strategy minting approvals) | Only the order gateway calls `submit_order` and imports broker code; it accepts only HMAC-sealed, expiring approvals minted from approved decisions; architecture tests on imports and call sites fail the build otherwise | Low: tests cover static imports and calls, not dynamic tricks such as `getattr`/`importlib` |
| T23 | Alerts are not delivered (mail server down, wrong address, spam folder) and an incident goes unnoticed | Every event is stored with its delivery status and logged; failures recorded as `failed`; circuit breaker; `trading notify test`; dashboard shows notifications and delivery state | Medium: "sent" means accepted by the SMTP server; watch the dashboard as well |
| T24 | Alert fatigue: too many messages and real ones get ignored | Severity floor, disabled kinds, de-duplication window, hourly cap (critical exempt) | Low–medium |
| T16 | Automatic halts cannot trip in a running system yet | Halts trip on account snapshots; the backtester and tests exercise them | Until Phase 6 records broker snapshots, nothing measures live equity; the kill switch is the manual stop |

## Known limitations at this stage

- This environment cannot reach data providers or brokers (network policy),
  so provider integrations are verified against mocked HTTP responses that
  follow each provider's documented format. They must be verified with real
  credentials before use (`docs/DATA_PROVIDERS.md`, "Verifying a provider").
- No historical index-constituents source is connected; backtests on a
  static universe carry survivorship bias, and every result says so.
- No backtest in this repository has been run on market data; all results in
  tests come from synthetic price paths and say nothing about profitability.
- Backtests send every order through the Phase 4 risk engine, with halts
  checked at session closes only. Backtests are long only.
- No model in this repository has been trained or evaluated on market data;
  every model result in tests comes from synthetic series with a known,
  injected effect (to show the pipeline finds it) or none (to show it does
  not invent one). Model outputs are not yet consumed by any strategy.
- Local sentiment is a lexicon, not a language model; no transformer is bundled.
- The Alpaca adapter is tested against mocked responses only; it has not been
  run against the Alpaca paper API from this environment. Verify it with paper
  keys before relying on it (docs/EXECUTION.md).
- Paper fills are simulated; paper results do not predict live results. The
  live-gate minimums measure operating history, not profitability.
- Account snapshots (and so the automatic halts) come from reconciliations;
  with `BROKER=none` there are none.
- Alerts are e-mailed only when SMTP is configured; real SMTP delivery has not been tested from this environment.
