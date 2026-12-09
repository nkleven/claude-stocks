# Paper trading and brokerage integration (Phase 6)

How orders reach a broker, how the system stays consistent with it, and what
it takes to trade live.

> **Paper results are not live results.** Paper fills are simulated by the
> broker (or by the in-process simulated broker); slippage, partial fills,
> queue position and market impact differ with real money. Nothing here
> predicts or promises returns.

## Brokers (`BROKER`)

| Value | What it is | Use |
|---|---|---|
| `none` (default) | no broker: no orders can be placed | data, signals, backtests |
| `simulated` | in-process paper broker (`backend/brokerages/simulated.py`): market orders fill at the latest quote or stored daily close, bracket legs trigger on `process()`, cash account (no margin, no shorting) | local demos and tests, no keys needed |
| `alpaca` | Alpaca REST API (`backend/brokerages/alpaca.py`): the **paper** endpoint in paper mode, the live endpoint only in live mode | real paper trading; live behind every gate |

The broker is chosen once at startup from the settings; nothing switches it or
the trading mode later (an architecture test checks that no code assigns the
mode or the live switches). With `SIMULATED_BROKER_STATE_PATH` the simulated
account is a JSON file read and written under an OS file lock on every
operation, so the API and the worker can share it.

### Connecting an Alpaca paper account

1. Create an account at <https://alpaca.markets>, open the **Paper Trading**
   dashboard and generate an API key (key id + secret). Paper keys only work
   against `https://paper-api.alpaca.markets`.
2. In `.env`: `BROKER=alpaca`, `ALPACA_PAPER_API_KEY_ID=…`,
   `ALPACA_PAPER_API_SECRET_KEY=…` (if empty, the `ALPACA_API_*` market-data
   keys are used for the paper account).
3. Check the connection without placing anything: `trading trade account`
   (account, positions; the account number is masked to its last four
   characters), then `trading trade reconcile`.
4. Run the worker (`trading worker run`, or the compose `worker` service with
   `--profile trading`).

This repository's tests use mocked Alpaca responses that follow Alpaca's
documented formats; the adapter has **not** been run against the real Alpaca
paper API from this environment (its network policy blocks the host). Verify it
with your paper keys before relying on it.

## The order path

```
signal ─▶ risk engine (RiskService.decide: decision stored, sealed approval)
       ─▶ OrderGateway.submit ─▶ journal row "pending_submit" (written first)
       ─▶ broker.submit_order(client_order_id) ─▶ journal row updated
       ─▶ reconciliation (fills, legs, trades, account snapshot, halts)
```

* **Idempotency.** `client_order_id = "ats-" + sha256(mode | signal_ref |
  decision time)[:28]`, where `signal_ref` names the strategy, its parameter
  hash, the symbol, the bar and the action. The journal row is written before
  the broker call under a unique constraint; a risk decision is unique per
  (mode, key). Re-running a slot, a second process, or a restart mid-cycle
  therefore cannot send the same order twice, and a signal that already has an
  open or filled order is never acted on again (a refused one may be retried
  in a later slot).
* **No blind retries.** Reads are retried with backoff. A submission is sent
  again only after looking the order up by `client_order_id` and finding
  nothing; a duplicate-id reply returns the existing order. When the answer is
  still unclear the journal row becomes `unknown` and reconciliation settles
  it: found at the broker → its real state; still unknown after
  `execution.unknown_order_grace_seconds` → `not_submitted` (never re-sent).
* **Bracket orders.** Entries are market orders with a broker-side stop-loss
  and take-profit (`gtc` by default, so the stop outlives the session and this
  system). Stops are rounded toward the entry, never away. An exit (a SELL
  signal) cancels the position's legs, waits for the cancellation to be
  confirmed (`cancel_confirm_timeout_seconds`), then sells at market.
* **Guards before any entry.** Reconciliation must succeed; the broker clock
  must say the market is open; the account must be active and unblocked; no
  margin is used (buying power = min(buying power, cash)); the
  pattern-day-trader guard stops entries in a sub-$25k account with 3+ day
  trades; a pre-trade discrepancy stops new entries in that symbol (or
  everywhere, for an account-level one) until a reconciliation is clean. Exits
  are not blocked by these (the kill switch still blocks everything).

## Reconciliation

`Reconciler.run` (every `execution.reconcile_interval_minutes` around the
session, before and after every cycle, and on demand) compares the journal with
the broker: copies order and leg states, opens trades for filled entries and
closes them when exits fill (realized P&L from fill prices; a position that
vanished without a visible fill is closed **without** a price — no P&L is
invented), and records discrepancies: `untracked_position`, `missing_position`,
`position_mismatch`, `fractional_position`, `unprotected_position` (critical:
shares without a working stop), `order_missing_at_broker`,
`unknown_broker_order`, `snapshot_refused`. Each run stores an account snapshot
(`source=broker:<name>`), which drives the automatic daily-loss and drawdown
halts from Phase 4. Results are in `reconciliations`.

## The worker

`trading worker run` (compose service `worker`) holds a Redis leader lock
(TTL 60 s, heartbeat every 20 s) so only one worker acts; losing the lock stops
submissions at once. Each pass runs what is due:

* first pass: a reconciliation (settles anything a crash left open);
* each `schedule.signal_interval_minutes` slot inside the trading window: one
  trading cycle (reconcile → signals → risk → orders → reconcile);
* reconciliations from 30 min before the open to 90 min after the close;
* after `daily_ingestion_time`: daily bars for the universe, once per session;
* paper only, catch-up: when the latest *completed* session's slot never ran and its
  bars are missing (new install, weekend/holiday or pre-open setup, host down at
  that time), that slot's ingestion runs now, and its market analysis runs if it can
  still finish before the next open. Completed slots are never re-run;
* after `daily_report_time`: the daily report, once per session.

Every job is stored in `worker_runs`; a completed job is not repeated for its
slot and a failed one is retried after 5 minutes, so a restarted worker resumes
where it stopped. In production the worker refuses to start without
`REDIS_URL`.

## Daily report

Built from stored records only (`daily_reports`): account change from broker
snapshots, trades closed (P&L, winners/losers, exit reasons), orders by leg and
status, risk decisions, reconciliations and controls. A day without records
reports nulls, not invented numbers.

## Live trading

All of these are required, and none is ever set automatically:

1. Settings: `TRADING_MODE=live`, `LIVE_TRADING_ENABLED=true`,
   `LIVE_TRADING_CONFIRMATION` set to the exact phrase in SETUP.md,
   `BROKER=alpaca`, and separate `ALPACA_LIVE_API_KEY_ID` /
   `ALPACA_LIVE_API_SECRET_KEY` (never taken from the paper or data keys, and
   refused if equal to the paper key). Checked at startup.
2. An administrator's authorization (`trading live authorize` or
   `POST /api/v1/trading/live/authorize` with a reason and `confirm: true`),
   bound to the SHA-256 of the trading config in force: any config change voids
   it.
3. The authorization is granted only with a paper track record meeting
   `paper_trading.min_trading_days` (sessions with a broker snapshot taken
   during regular hours) and `min_closed_trades` (paper round trips with an exit
   price), and with no kill switch or halt active.

Every live cycle re-checks all three. Revoking (`trading live revoke`, trader
or admin) stops live orders at the next cycle. In live mode `trading trade
cycle` asks for a typed phrase every time.

## API and CLI

| API (`/api/v1/trading`) | CLI | Role |
|---|---|---|
| `GET /status`, `/orders`, `/orders/{id}`, `/trades`, `/trades/{id}`, `/reconciliations`, `/reconciliations/{id}`, `/worker-runs`, `/reports`, `/reports/{date}`, `/live/status` | `trading trade status\|orders\|trades\|reconciliations\|runs\|report`, `trading live status` | viewer |
| `GET /account` (asks the broker) | `trading trade account` | viewer |
| `POST /reconcile`, `POST /cycle` (`confirm: true`), `POST /reports/{date}` | `trading trade reconcile\|cycle`, `trading trade report --generate` | trader |
| `POST /live/revoke` | `trading live revoke` | trader |
| `POST /live/authorize` (`confirm: true`) | `trading live authorize` (typed phrase) | admin |

Broker errors (including refused credentials) are returned as 502, never as our
own 401/403.

## Limitations

* The Alpaca adapter is verified only against mocked responses here.
* Market entries only (no limit entries); long only; whole shares only.
* The simulated broker fills market orders in full at one price and checks
  legs only when `process()` runs (each reconciliation); gaps through a stop
  fill at the gap price, not the stop.
* Alerts are log lines (warning/error) until Phase 7 adds notifications.
* No order replace/modify: exits cancel and re-submit.
