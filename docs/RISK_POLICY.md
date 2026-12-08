# Risk Policy

Applies to the paper account today and to any live account later. The limits
live in `config/trading.yaml` (`risk:`). Each immutable service bundle is
fingerprinted (`config_sha256`) on decisions, orders, backtests and cycle jobs.
Paper administrators may save a versioned, audited settings overlay; the worker
reloads it between ticks. Already-running work retains its original bundle.
UI risk maxima cannot exceed installation ceilings or the unchanged hard bounds
in `backend/core/config.py`; minimum liquidity can only increase. Trading hours
can only narrow. The reviewed `paper_settings_ceilings.max_open_positions: 8`
permits the Active preset without changing Balanced's five-position default.
All other risk ceilings use the YAML defaults.

Live mode ignores the overlay and refuses settings/reset writes. Its startup
configuration and authorization gate are unchanged; changes still require the
existing review/restart/authorization procedure.

**Nothing that predicts can change a limit.** The risk engine
(`backend/risk/engine.py`) is a pure function of the proposal, portfolio,
market and control state. Strategies, the scanner, the regime engine and the ML
models produce *inputs* only. Architecture tests (`tests/unit/test_architecture.py`)
forbid strategy, AI and scanner code from importing the broker or gateway. Only
the gateway sends orders, and it accepts only an HMAC-sealed approval from the
engine.

## 1. Limits (initial configuration)

| Limit | Config key | Value | Check |
|---|---|---|---|
| Risk per trade (entry to stop × qty) | `max_risk_per_trade_pct` | 0.5 % of equity | `risk_per_trade` |
| Open risk across positions and pending entries | `max_portfolio_risk_pct` | 2 % of equity | `portfolio_risk` |
| Single position | `max_position_pct` | 20 % of equity | `position_size` |
| Gross exposure (no leverage) | `max_gross_exposure_pct` | 80 % × regime multiplier | `gross_exposure` |
| One sector (unknown sectors grouped) | `max_sector_exposure_pct` | 40 % | `sector_exposure` |
| Highly correlated group (ρ ≥ 0.70, 60 sessions) | `max_correlated_exposure_pct` | 25 % | `correlated_exposure` |
| Open positions | `max_open_positions` | 5 | `open_positions` |
| Orders per day | `max_orders_per_day` | 20 | `order_rate` |
| Liquidity | `min_avg_dollar_volume` | $20 M ADV | `liquidity` |
| Participation | `max_participation_of_adv` | 1 % of ADV shares | `participation` |
| Daily loss → halt | `max_daily_loss_pct` | 1.5 % from start-of-day equity | `daily_loss` |
| Drawdown → halt | `max_drawdown_pct` | 8 % from peak equity | `drawdown` |
| Stop required on entries | `require_stop_loss` | yes | `stop_loss` |
| Short selling | `allow_short` | no | `short_selling` |

Validators reject inconsistent configurations: for example, portfolio risk
below per-trade risk, or a position cap above the gross cap.

An explicitly confirmed administrator **paper-run reset** closes positions only
with sealed risk approvals and requires a clean flat account before archival.
It may rebase paper loss references and clear its halt as a separately audited
human action. It cannot change limits or clear/bypass the kill switch. The new
run has separate evidence and remains manually paused. This is distinct from
automatic next-session daily-loss recovery, which never rebases drawdown.

### How open risk is counted
For each holding: `(market price − active stop) × qty`. A holding or pending
entry **without a known stop counts its full value** as risk, so missing data
makes the check stricter, never looser. Pending entries count their
`(entry − stop) × qty`.

## 2. Order of checks

`kill_switch → order_valid → portfolio_state → trading_halt → daily_loss →
drawdown → market_hours → data_freshness → duplicate_order → order_rate`, then
for opening orders `stop_loss → short_selling → market_regime → liquidity →
open_positions → risk_per_trade → portfolio_risk → position_size →
gross_exposure → sector_exposure → correlated_exposure → participation →
buying_power`. Reduce-only orders get `close_position`.

Every check is evaluated and stored with the decision (`risk_decisions`), not
just the first failure. Each sizing check reports the most shares it allows, and
the smallest of these sets the size (`binding_limit`). An approval expires after
`approval_ttl_seconds`.

## 3. Market regime

The regime engine (`backend/regime/`) labels each session `strong_bullish`,
`moderate_bullish`, `neutral`, `moderate_bearish`, `strong_bearish` or
`unknown`, using completed daily closes. The human-written rules in `regime:`
map each label to three things: whether new entries are allowed, a gross-exposure multiplier
in [0, 1], and whether positions should be exited. Rules can only **tighten**.
`unknown` (missing or short index history, or any computation error) always
blocks new entries. It does **not** force exits: positions are never closed
because data is missing.

## 4. Exits (`exits:`)

Shared by backtests and the trading loop, and decided on completed daily candles only:

- **Protective stop and target**: bracket legs at the broker, placed with every entry.
- **Trailing stop**: highest close since entry − 3 ATR(14), active after +1R.
  The stored stop is only ever raised. In the trading loop it is checked against
  completed closes. The broker-side stop stays at the initial level, so
  intraday protection never depends on the system being up.
- **Trend invalidation**: a close below SMA(20), after at least 2 sessions.
- **Time exit**: 10 sessions; extended while the trend is intact, up to 20.
- **Regime exit**: when the regime rule says `exit_positions`.
- **Earnings**: exit within 1 session of a scheduled report (`exit_before`), or hold.

In the trading loop, a policy exit is a CLOSE order that passes through the risk
engine, releases the bracket legs and goes through the gateway. If a position's
daily data is missing or stale, no exit decision is made: its broker stop stays
and a `market_data_failure` notification is sent.

## 5. Halts and the kill switch

| Control | Set by | Blocks | Cleared by |
|---|---|---|---|
| Daily-loss halt | automatic, at reconciliation | new entries | administrator, or guarded next-session recovery in paper only |
| Drawdown halt | automatic, at reconciliation | new entries | administrator (reason + confirm) |
| Kill switch | trader or administrator | **every order**, exits included | administrator (reason + confirm) |

An **administrator** reset re-bases reference equity; limits do not change.
Paper-only `autopilot.auto_clear_daily_loss_halt` defaults to true. At the next
session's open, it clears only an earlier session's daily-loss halt after a
discrepancy-free reconciliation in the preceding 30 minutes and a fresh,
clean current-session reconciliation with the same broker. Current daily loss
and drawdown must both be below their limits. This automatic recovery **never
re-bases peak equity**, clears a drawdown halt, changes limits, or turns off the
kill switch. A daily-loss halt escalates to drawdown if subsequent snapshots
breach that limit. Recovery is audited and notified; it is refused in live mode.

### Paper autopilot pause

Autopilot pause is a separate, persistent **entry-only** control. Traders and
administrators may pause or resume through `/api/v1/autopilot/pause` and
`/resume`, with a reason. Resume cannot clear a halt or the kill switch.
The worker keeps reconciling, generating exit decisions, ingesting data,
analyzing the market and reporting while paused. Every submitted exit still
needs the risk engine's sealed approval.

Pause is checked before an entry proposal and immediately before submission.
It does not cancel broker orders already submitted: in-flight/resting entries
may fill, and their broker-side protective stops and targets remain active.
Use the existing emergency procedure for an emergency, not autopilot pause.
Risk halts always take precedence in the displayed state. Clearing a halt does
not erase a previously requested pause. The autopilot controls refuse live
mode; they never modify risk limits.

Broker failures add a separate persisted entry suspension. Retries use the
existing exponential-backoff circuit breaker for safe reads, not blind order
resubmission. Entries resume only after broker clock health and a clean
reconciliation; discrepancies alone cannot release an existing suspension.
Only transitions send the separate `autopilot` notification. Manual pause,
drawdown halt and kill switch always retain precedence. Missing daily bars
block only the affected symbol's new entries after bounded backfill attempts.

## 6. Emergency procedure

This runs on every trading cycle and reconciliation while the system is halted or kill-switched,
and immediately when the kill switch is activated through the API
(`TradingService._emergency`):

1. **Disable new entries.** Enforced by the risk engine (`trading_halt` / `kill_switch`).
2. **Cancel pending entry orders** (`cancel_pending_entries_on_halt: true`).
   Unfilled entry orders are cancelled at the broker, and the cancellation is
   confirmed and journaled. An entry the system cannot cancel is reported, for
   example when its submission state is unknown or the broker refuses.
3. **Reconcile.** The procedure runs after a successful reconciliation, so it
   acts on the broker's view, not on stale journal state.
4. **Apply the configured position policy** (`emergency_position_policy`):
   - `hold_with_stops` (default): keep positions, with their stops at the
     broker. Any position *without* a working stop is reported as unprotected.
   - `flatten_when_safe`: close positions with risk-checked CLOSE orders,
     **only if** the broker is reachable, the broker says the market is open,
     and the symbol has a fresh, valid price. Otherwise the position is held and
     the reason recorded. Flattening never happens under the kill switch,
     because the kill switch blocks every order by design.
5. **Notify.** An `emergency_shutdown` notification (critical, de-duplicated)
   lists cancellations, unprotected positions, closes and held positions. A
   `risk.emergency_procedure` audit event stores the same.
6. **Require review.** Only an administrator can clear the halt or kill switch,
   with a reason and explicit confirmation.

The procedure is idempotent: final orders are not touched again, and a close is
never sent twice for the same completed candle.

## 7. Notifications related to risk

`risk_breach` (halt), `emergency_shutdown` (kill switch or emergency
procedure), `order_rejected` (broker refused an approved order),
`partial_fill`, `market_data_failure`, `reconciliation` (discrepancies),
`broker_failure`, `stop_loss_hit`, and `model_drift` (reserved for the model
monitor). Severity defaults are in `backend/core/events.py`.

## 8. Known limitations

- Correlation, sector and liquidity checks use stored daily data. Sector is
  `unknown` unless the instrument row has one, and unknown sectors share one
  bucket, which is conservative.
- The trailing stop is enforced on daily closes by the trading loop, not as a
  broker-side trailing order.
- None of these limits has been exercised against a real brokerage account.
  The broker is simulated in tests. See `PAPER_TRADING_VALIDATION.md`.

## Daily scanner reference-account previews

The daily scanner risk preview calls the
pure independent RiskEngine with an explicitly hypothetical empty cash account
(default reference equity $20,000) and next-session time. It does not read a live
account, mint an approval, place an order or modify risk limits. Each candidate
is sized separately; the top-20 list is not an allocatable combined portfolio.

Spread and slippage allowances reduce quantity; actual gaps can exceed modeled
losses. Stops do not guarantee fill prices. All real account holdings, aggregate
risk, daily loss, drawdown, controls, current quotes and tradability must pass
the normal independent execution checks before any separately authorized order.
Publication requires the configured nominal reward/risk minimum (initially 2)
and positive cost-adjusted reward/risk; both are retained. The objective scoring
category uses cost-adjusted reward/risk. The most restrictive independent sizing
limit controls quantity. Unknown spreads use the configured maximum allowance,
not an invented quote. A zero-share or rejected preview cannot be published.

These are not actual-account approvals. The preview assumes no existing
positions, losses or drawdown, so account-level position count/aggregate risk
are not allocation advice for the full list. Existing execution limits remain
unchanged: 0.5% trade risk, 5 positions, 2% aggregate open risk, 1.5% daily loss,
8% drawdown and 20% position exposure under the default policy.
See [SCANNER_VALIDATION.md](SCANNER_VALIDATION.md) for validation limitations.
