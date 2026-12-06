# Risk engine (Phase 4)

The risk engine decides whether an order may be placed and how large it may
be. Strategies, people and (from Phase 5) AI models can only *propose* orders;
the engine has the final say, and no code path reaches a broker without it.

> **Not a guarantee against losses.** The limits bound how much is put at risk
> per decision under the assumptions below (fills near the reference price,
> stops honoured). Gaps through a stop, halted markets, broker failures and
> fast markets can all lose more than a limit suggests.

## Design

* **A pure function.** `RiskEngine.evaluate(proposal, portfolio, market,
  controls) → RiskDecision` (`backend/risk/engine.py`). Inputs are frozen value
  objects (`backend/risk/models.py`); the engine keeps no state between calls,
  does no I/O and imports nothing from strategies, AI, backtesting, execution,
  brokers or the API. The same inputs always give the same decision.
* **Every check is recorded.** A decision carries one `CheckResult` per check:
  pass or fail, a plain-language message, the values observed and the limit
  compared against, and for sizing checks the most shares that limit allows.
  Stored decisions keep all of it (`risk_decisions.checks`).
* **Limits come only from the config.** The `risk:` section of
  `config/trading.yaml` is validated at startup against hard ceilings (for
  example risk per trade ≤ 2%, gross exposure ≤ 100%, no leverage) and frozen
  for the life of the process. Nothing in the engine, the API, the CLI or a
  strategy can change a limit at runtime; a change needs an edit to the file
  and a restart, and the file's SHA-256 is recorded with every decision and in
  the startup audit event.
* **Missing data never loosens a limit.** An unknown price, volume or
  correlation makes the relevant check fail or count against the order (an
  unmeasurable correlation is treated as correlated).

## Checks

Evaluated in this order for every proposal. An opening order (`intent=open`)
must pass all of them. A reduce-only order (`intent=close`) is never blocked by
a halt, a loss limit, the daily order limit or an unusable portfolio reading,
because closing reduces risk; only the kill switch blocks exits.

| Check | Fails when | Opening | Closing |
|---|---|---|---|
| `kill_switch` | the kill switch is on | ✔ | ✔ |
| `order_valid` | empty symbol or key, non-positive prices, target on the wrong side | ✔ | ✔ |
| `portfolio_state` | equity, start-of-day equity or peak not positive; cash or buying power not finite | ✔ | — |
| `trading_halt` | trading is halted (daily loss or drawdown) | ✔ | — |
| `daily_loss` | loss since the start of the day ≥ `max_daily_loss_pct` | ✔ | — |
| `drawdown` | loss from the peak ≥ `max_drawdown_pct` | ✔ | — |
| `market_hours` | no session, or submission outside `schedule.trading_window_*` | ✔ | ✔ |
| `data_freshness` | no price, price not positive, stale, data issues, or timestamped after submission | ✔ | ✔ |
| `duplicate_order` | idempotency key used or pending; an order for the symbol pending; a position already open (no adding) | ✔ | ✔ |
| `order_rate` | `max_orders_per_day` reached | ✔ | — |
| `stop_loss` | no stop (when `require_stop_loss`), or stop not below (buy) / above (sell) both the reference and market price | ✔ | n/a |
| `short_selling` | opens a short while `allow_short` is false | ✔ | n/a |
| `liquidity` | no volume history, or average dollar volume < `min_avg_dollar_volume` | ✔ | n/a |
| `open_positions` | held plus pending positions ≥ `max_open_positions` | ✔ | n/a |
| sizing checks (below) | the limit leaves room for no whole share | ✔ | n/a |
| `close_position` | no position to close, or the order does not reduce it | n/a | ✔ |

"At the limit" counts as reaching it: a 2.00% daily loss against a 2% limit
halts (comparisons use a 1e-9 tolerance so floating-point noise cannot decide).

### Sizing

Each sizing check gives the most whole shares its limit allows; the approved
quantity is the smallest of them (and of `requested_qty`, if the proposal asks
for fewer). `binding_limit` names the check that set the size, or the first
check that failed.

| Check | Most shares allowed |
|---|---|
| `risk_per_trade` | `floor(equity × max_risk_per_trade_pct / |market price − stop|)` (volatility-adjusted: a wider stop means fewer shares) |
| `position_size` | `floor(equity × max_position_pct / price)` |
| `gross_exposure` | room under `equity × max_gross_exposure_pct` after holdings **and pending entries** |
| `correlated_exposure` | room under `equity × max_correlated_exposure_pct` after holdings and pending entries whose daily returns correlate ≥ `correlation_threshold` with the symbol over `correlation_lookback_days` (unmeasurable, i.e. fewer than `max(10, lookback/2)` overlapping returns, counts as correlated; direction is ignored) |
| `participation` | `floor(max_participation_of_adv × average daily share volume)` over `liquidity_lookback_days` |
| `buying_power` | `(buying power − pending entries × (1 + buffer)) / (price × (1 + buffer))`, buffer = `buying_power_buffer_pct` for spread, slippage and fees |

Pending exits do not free capacity until they fill. An order is only approved
if at least one of the engine's own limits sized it; a requested quantity
alone is never enough.

## Kill switch and halts

Both are stored in one row (`risk_state`) and read on every evaluation.

* **Kill switch.** Blocks every order, exits included. Any trader can turn it
  on (`POST /api/v1/risk/kill-switch/activate`, `trading risk kill-switch on`);
  turning it on twice changes nothing. Only an administrator can turn it off,
  with a reason and an explicit confirmation (`confirm: true` in the API; the
  CLI asks the operator to type `RESUME TRADING` and has no bypass flag).
* **Automatic halts.** Each account snapshot (`RiskService.record_account_snapshot`)
  is measured against both loss limits. Reaching either sets the halt: no new
  positions, exits still allowed. Recovering equity does not clear it. Only an
  administrator can reset it, with a reason and the same confirmation.
  * Daily-loss reference: the equity of the last snapshot before the current
    session's open (the previous day's close); with no earlier snapshot, the
    first snapshot of the session.
  * Drawdown reference: the highest equity recorded (the peak).
  * A **reset** does not change any limit. It re-bases the daily-loss reference
    for the current session and the peak to the latest equity, so the loss
    already taken does not halt trading again immediately; a further loss of
    the full limit does.
* **Audit.** `risk.kill_switch_activated`, `risk.kill_switch_deactivated`,
  `risk.halted` (with equity, reference, loss and limit), `risk.halt_reset`
  (with the previous state and the re-based references) and `risk.evaluated`.

> **Current state:** account snapshots come from the broker in Phase 6. Until
> then halts are exercised by tests and by the backtester; nothing in the
> running system records snapshots on its own yet.

## Approvals and the order gateway

* `approve(decision)` (`backend/risk/approval.py`) turns an approved decision
  into an `ApprovedOrder` sealed with an HMAC over every field, using a key
  that exists only in the process's memory. It refuses a rejected decision.
  An approval expires after `risk.approval_ttl_seconds` (default 60 s).
* `OrderGateway.submit` (`backend/execution/gateway.py`) is the only code that
  calls a broker. It accepts only an intact, unexpired approval (an altered
  quantity, symbol, side, price or expiry breaks the seal) and refuses an
  idempotency key it has already submitted. Until Phase 6 persists submitted
  orders, that memory is per process.
* There are no broker adapters yet (Phase 6), so nothing is ever sent to a
  broker.

### Architecture tests

`tests/unit/test_architecture.py` reads the source rather than trusting
convention:

* the pure risk modules import only config, enums, errors, sizing and each
  other; no risk module imports strategies, AI, backtesting, execution,
  brokers or the API;
* no chain of imports from strategy (or AI) code reaches the gateway, a
  broker, the approval module, the risk service or its repository;
* only the gateway imports broker code or calls `submit_order`; only the
  approval module constructs an `ApprovedOrder` or calls the sealing function
  (and no test calls it either);
* the backtester calls `RiskEngine.evaluate` and never sizes orders itself;
* the risk config is frozen.

## Backtests

The backtester (`backend/backtesting/engine.py`) sends every entry and exit
through the same engine with the same limits:

* orders are market-on-open: they are evaluated at a session's close against
  that close's prices and fill at the next open; the trading window and kill
  switch do not apply in a simulation;
* entries are evaluated in order of signal confidence, and each approved one is
  pending for the next (so gross, correlated and buying-power room shrink);
* daily loss is measured close to close; reaching a limit halts entries
  (exits continue). `backtest.daily_loss_halt_reset` (default `next_session`)
  and `backtest.drawdown_halt_reset` (default `never`) say when a simulated
  halt clears, standing in for an administrator. A drawdown reset re-bases the
  peak to the previous close. Halts and resets are stored in
  `backtests.risk_events` and summarised in the warnings;
* `order_stats` counts `risk_rejected_<check>`, `risk_reduced_by_<check>` (for
  entries), `exit_rejected_<check>`, `halt_daily_loss`, `halt_drawdown` and
  `decisions_while_halted`.

## Dry runs

A person can see what the engine would decide without placing anything:

```bash
trading risk evaluate AAPL --equity 100000 --cash 100000 --stop 180 --side buy --intent open
curl -X POST localhost:8000/api/v1/risk/evaluate -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"proposal": {"symbol": "AAPL", "side": "buy", "intent": "open", "stop": 180},
       "portfolio": {"equity": 100000, "cash": 100000}}'
```

* The portfolio is the one you describe (defaults: buying power = cash,
  start-of-day equity = equity, peak = the larger of the two). The kill switch
  and halt are the real stored ones.
* Market inputs come from stored daily bars available at the moment of the
  request: the latest close (judged fresh or stale by
  `data.quality.max_daily_bar_age_sessions`), average volume and dollar volume,
  and daily returns for correlation. Today's bar is not used before the close.
  Phase 6 will use live quotes for the price.
* The decision is stored (`mode = dry_run`) with every check, the portfolio and
  market inputs and the controls, and audited. A dry run never sets or clears a
  halt. An idempotency key can be evaluated once per mode (409 on reuse).

## API and CLI

| Endpoint | Role | CLI |
|---|---|---|
| `GET /api/v1/risk/status` | viewer | `trading risk status` |
| `POST /api/v1/risk/kill-switch/activate` `{reason}` | trader | `trading risk kill-switch on --reason …` |
| `POST /api/v1/risk/kill-switch/deactivate` `{reason, confirm: true}` | admin | `trading risk kill-switch off --reason …` |
| `POST /api/v1/risk/halt/reset` `{reason, confirm: true}` | admin | `trading risk reset-halt --reason …` |
| `POST /api/v1/risk/evaluate` | trader | `trading risk evaluate …` |
| `GET /api/v1/risk/decisions` | viewer | `trading risk decisions` |
| `GET /api/v1/risk/decisions/{id}` | viewer | `trading risk decision ID` |

The CLI runs with the operator's direct access to the database and records the
actor as `cli`. There is no endpoint or command that changes a limit.

## Configuration

`risk:` in `config/trading.yaml` (defaults shown; ceilings in brackets):

| Key | Default | Meaning |
|---|---|---|
| `max_risk_per_trade_pct` | 0.005 [≤ 0.02] | equity at risk between entry and stop |
| `max_position_pct` | 0.10 [≤ 0.50] | position value |
| `max_gross_exposure_pct` | 0.80 [≤ 1.0] | holdings plus pending entries; no leverage |
| `max_daily_loss_pct` | 0.02 [≤ 0.10] | halts new positions |
| `max_drawdown_pct` | 0.10 [≤ 0.50] | halts new positions |
| `max_correlated_exposure_pct` | 0.25 | value of a correlation cluster |
| `correlation_threshold` | 0.70 | correlation that joins a cluster |
| `correlation_lookback_days` | 60 | daily returns used |
| `max_open_positions` | 10 | held plus pending |
| `max_orders_per_day` | 20 | opening orders blocked after this |
| `min_avg_dollar_volume` | 20,000,000 | liquidity floor |
| `max_participation_of_adv` | 0.01 [≤ 0.25] | order size vs. average daily shares |
| `liquidity_lookback_days` | 20 | window for average volume |
| `buying_power_buffer_pct` | 0.005 [≤ 0.10] | reserve per share for costs |
| `approval_ttl_seconds` | 60 [5–900] | how long an approval stays valid |
| `require_stop_loss` | true | every opening order needs a stop |
| `allow_short` | false | opening shorts |

Cross-field rules: risk per trade ≤ daily loss ≤ drawdown; position ≤ gross
exposure.

## Limitations

* No account snapshots are recorded outside tests and backtests until the
  Phase 6 broker integration; until then the automatic halt cannot trip in a
  running system.
* Dry-run prices are the latest stored daily close, not a live quote.
* Gateway duplicate protection is per process until Phase 6 stores orders.
* Correlation uses daily close-to-close returns over a fixed window; clusters
  can change quickly in a crisis, when correlations rise.
* Pattern-day-trader rules, wash sales and short-sale restrictions are not
  checked (shorting is disabled by default).
* Halts and the kill switch are global: one account per deployment.
