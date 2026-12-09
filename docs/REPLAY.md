# Historical worker replay

Replay is an engineering check of paper automation, **not paper-trading evidence,
a strategy backtest or a promise of profit**. It runs the real `TradingWorker`,
scanner, regime service, strategies, risk engine, sealed order gateway,
reconciliation and reports against stored history and a simulated account.

## Run

With historical adjusted daily bars already stored in the configured database:

```bash
trading replay --start 2024-01-16 --end 2024-04-10
# Optional: choose a NEW evidence directory.
trading replay --start 2024-01-16 --end 2024-04-10 --output data/replays/check-1
```

The default output is a new, git-ignored `data/replays/<unique-id>` directory.
Existing directories are refused, never reset or overwritten. Invalid dates,
empty session ranges and configured live mode are refused before creating
replay records. The configured source is only read: market instruments, bars,
news, earnings and the current validated paper settings overlay. The effective
settings become the isolated replay's baseline; its later local settings changes
are recorded separately. Source orders, users, model/credential vault records
and account history are not copied.

Every replay creates its own migrated SQLite database, persistent simulated
broker account and in-process cache. It never constructs the configured external
broker, contacts data providers, sends SMTP mail or pings an external heartbeat.
The operator's paper account, live gate and risk engine are unchanged.

## What actually runs

Warm-up ingestion loads only history available by the session before the range.
Then an injected clock drives the normal worker schedule: pre-open and periodic
reconciliation, news, trading cycles and exits, weekly earnings/instruments,
post-close ingestion with bounded gap recovery, scanner/regime/model monitoring,
and daily/weekly/monthly reports when due.

Session times come from the exchange calendar, including holidays, DST and
early closes. Virtual healthy-cache heartbeats cover accelerated time; transport
loss and lost leadership still fail closed. No worker/risk decisions are stubbed.
Start, completion and explicit worker restarts are audited with actor/reason.
Normal decision, halt, fallback and order audits remain in the replay database.

Bars are hidden until both their exchange close and stored availability.
Optional provider-supplied bar/news availability is preserved on ingestion:
it can delay availability, never move a candle before its exchange close or
backdate news ahead of the normal availability rule. Scheduled earnings use
stored ingestion/update timestamps. Future data cannot be made available by
advancing ingestion without advancing the replay clock.

## Evidence and outcomes

Each completed replay produces `replay.db`, `account.json`, `config.json` and
`result.json`. The result records the exact effective configuration hash
(separate from the source YAML hash), final configuration hash/settings versions,
input fingerprint, source data coverage,
job counts, failures, missing mandatory jobs, order/trade counts, invariant
violations and final reconciliation status.

At every checkpoint the local simulated-exchange oracle checks that each
position has sufficient working protective-stop quantity, even during an
injected API-transport outage. Final checks reject duplicate/unjournaled parent
orders, orders without approved risk decisions, unresolved jobs, missing
per-session ingestion/analysis/reports and an unsettled final reconciliation.

`passed` means those automation checks passed, not that returns are acceptable.
`inconclusive` means no order path was exercised. `failed` means a check or
mandatory job remains unresolved. The latter two produce a nonzero command exit.
Transient failures remain visible even after recovery; they are not erased.

Limitations are also embedded in every result:

- Fills use available daily closes, not intraday paths, realistic queues,
  liquidity or partial fills. Stops can gap and are not guaranteed fill prices.
- Stored adjusted data can contain revisions and survivorship bias. Tradability
  is assumed for active stored instruments, not proven historical account
  eligibility. This is not a point-in-time full-market performance study.
- Missing historical news/earnings and production model history are not invented.
  Empty source feeds are reported in the coverage counts.
- These are `simulated` results and never advance the real 90-day paper program.

## Regression harness

```bash
pytest -q tests/integration/test_replay.py
```

The suite uses explicitly synthetic history and actual services. It covers
clean and combined-chaos 60-session runs, DST/holidays, broker read outages, lost
submit replies, bounded provider recovery, Redis transport loss between approval
and submission, and a fresh spawned Linux process killed with SIGKILL after the broker
durably accepted an order but before reconciliation. A newly constructed worker
and broker recover from persistent records without resubmitting it.

Separate clock-driven tests verify that only prior-session daily-loss halts can
clear after clean pre-open/open reconciliation; drawdown and the kill switch
remain blocked. A negative oracle test deliberately removes a simulated stop
and verifies that the invariant check detects it. The standard SQLite and
PostgreSQL CI suites collect these tests. Browser setup/control-center acceptance
remains dependent on the later UI layers.
