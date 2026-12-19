# Runbook

The operating manual's entry point. Infrastructure procedures for the Docker
deployment (deploy, upgrade, backups, broker, database, Redis, credential leak)
are in [RUNBOOKS.md](RUNBOOKS.md). The Azure plan is in
[DEPLOYMENT_AZURE.md](DEPLOYMENT_AZURE.md). This file adds the trading, security and
model procedures.

`ats exec api trading …` runs the CLI inside the deployment (alias in
RUNBOOKS.md). On Azure: `az containerapp exec -n ats-<env>-worker --command "trading …"`.

**For uncertain entry conditions, pause Autopilot while investigating.** Pause
blocks new entries while exit management continues. For an emergency, use
**Risk → Kill switch** and give a reason. The kill switch blocks every new order,
including automated closes; existing broker-side orders remain in place.

| Situation | Section |
|---|---|
| Deploy, upgrade, roll back | RUNBOOKS.md: Deployment / Upgrade |
| Backup, restore | RUNBOOKS.md: Backups and restore |
| Kill switch, halts | RUNBOOKS.md: Kill switch and halts; §1 below |
| Emergency notification received | §1 |
| Order rejected / partial fill | §2 |
| Market data failure | §3 |
| Model drift | §4 |
| Paper-validation review | §5 |
| Lost MFA device | §6 |
| Key rotation or compromise | §7 |
| Organization broker credential compromise | §8 |
| Database role setup | §9 |
| Live trading | RUNBOOKS.md: Live trading; §10 |
| Paper account reset is unfinished | §11 |
| First-run setup cannot finish | §12 |
| Dashboard evidence or health is missing | §13 |
| Notifications are missing or partially delivered | §14 |

## 1. Emergency procedure fired (`emergency_shutdown` notification)

What already happened automatically (RISK_POLICY §6):
1. Entries were blocked.
2. Unfilled entry orders were cancelled.
3. Positions were handled by `emergency_position_policy`.

Your steps:
1. Read the notification. It lists the cancelled orders, entries that could not
   be cancelled, **unprotected positions**, closes, and held positions. The same
   data is in the audit event `risk.emergency_procedure`.
2. **Uncancellable entries**: look them up at the broker (dashboard or
   `trading trade orders`). Cancel them at the broker by hand if they are still
   open. Then `trading trade reconcile`.
3. **Unprotected positions** have no working stop at the broker. Place a stop
   at the broker by hand, or close the position by hand while the market is
   open. Record what you did in the halt-reset reason later.
4. Find the cause in **Risk** and **System health**: daily-loss or drawdown halt,
   operator kill switch, or reconciliation discrepancy.
5. Clearing: an administrator uses **Risk** to reset a halt or deactivate the
   kill switch, with a reason and the displayed typed confirmation. Existing
   MFA requirements still apply. Do it only after the cause is understood.
   The optional paper-only daily-loss recovery can clear that specific halt at
   the next session's open after a clean pre-open reconciliation. Drawdown
   halts and the kill switch never clear automatically.

## 2. Order rejected or partial fill
- `order_rejected`: the broker refused an order the risk engine approved.
  Typical causes are buying power, an asset that is not tradable or shortable,
  or a market closed for that order type. The order is journaled as rejected;
  nothing retries it. Check `trading trade orders` and the broker message. A
  rejected **exit** leaves the position on its broker stop. Re-run the cycle
  after fixing the cause, or close the position by hand.
- `partial_fill`: informational. The journal tracks the filled quantity.
  Check at the broker that the stop leg covers the filled shares. Entries are GTC
  (`execution.entry_time_in_force`), and nothing cancels an aging partial entry
  automatically except the emergency procedure. If the remainder should not
  fill any more, cancel it at the broker, then run `trading trade reconcile`.

## 3. Market data failure (`market_data_failure`)
No entry or exit decision is made for a symbol with missing or stale bars. No
prediction is produced: the forecast reports the quantity as missing (null)
rather than guessing.
Positions keep their broker stops.
1. `trading coverage`, `trading gaps <symbol>` and the ingestion logs (`worker` job `ingestion`).
2. Check the provider status and keys. Re-run ingestion for the symbols.
3. If data stays unavailable while you hold positions, decide by hand. The
   system will not flatten on missing data.

## 4. Model drift (`model_drift`)
The monitor (`trading ai monitor`, also run daily by the worker) compares live
predictions with resolved outcomes. Drift means one of these:
- the live primary metric is below the validation baseline by more than the
  tolerance;
- the calibration error is above `ai.validation.max_calibration_error`;
- a feature's PSI is ≥ `ai.monitoring.psi_alert`.

1. Read the report: `GET /api/v1/ai/monitoring` or `trading ai monitor`. Check
   the number of observations; under `min_observations` there is no verdict.
2. If performance or calibration drifted: `trading ai rollback <family>`
   restores the previous approved model (admin, MFA). `trading ai retire <id>`
   removes the model. Strategies keep working without models, because the AI
   component of the scanner score is skipped.
3. Retrain (`trading ai train-suite`), validate, then approve and promote.
   Approval and promotion are always manual and admin-only.
4. Feature drift alone means the market changed. Watch it; it is not
   automatically a reason to roll back.

Models never change risk limits. Nothing here touches `risk:`.

## 5. Paper-validation review (weekly)
`trading live validation --write reports/paper_validation.md`. Verdicts are
`insufficient_data`, `failing` or `criteria_met`; see
PAPER_TRADING_VALIDATION.md. On `failing`, investigate the failed criterion
before counting further days. On `criteria_met`, archive the report with
`config_sha256`. Live trading still needs the separate procedure (§10).

## 6. Lost MFA device
First try a saved one-use recovery code in the sign-in form, with the password.
A lost passkey: sign in with another passkey, an authenticator code or a recovery
code, then remove the lost passkey under **Account security** (password needed;
this signs out every other session).
Using a recovery code revokes older sessions and is audited without recording the
code. Enrollment shows ten codes only once. The database holds only user-bound
hashes; neither an administrator nor a database restore can recover their plaintext.
To replace a lost authenticator, disabling MFA requires the password and another
unused recovery code; then enroll again. Regenerating codes instead requires the
password and a fresh authenticator code (`POST /api/v1/auth/mfa/recovery-codes`),
revokes old codes and sessions, and shows the new codes once.

If no codes are available:

1. The user asks an administrator, who verifies the user's identity outside the
   system.
2. The administrator (with their own MFA session) calls
   `POST /api/v1/users/{username}/mfa/reset`. This disables MFA, clears the
   seed and recovery hashes, revokes all the user's tokens, and is audited.
3. The user signs in with the password and enrols again.

If the **only** administrator lost their device: from the host, run
`trading create-user <new-admin> --role admin` and enrol MFA for the new
account. Then reset the old account and deactivate the temporary one. CLI access
means host access, so this is audited by the host, not by the app.

## 7. Key rotation and compromise

| Key | Routine rotation | On compromise |
|---|---|---|
| `JWT_SECRET` | Replace and restart; everyone signs in again | Same, immediately; review `audit_events` logins |
| `CREDENTIAL_ENCRYPTION_KEYS` | Prepend a new Fernet key (comma-separated, newest first) and restart. Re-encrypt with `Vault.rotate` (no CLI yet: run it from a maintenance shell). Then remove the old key | Treat every stored broker key and MFA seed as exposed. Rotate those keys at the broker (§8) and reset everyone's MFA (§6) |
| `MODEL_SIGNING_KEY` | Retrain, or keep the old key until the models are replaced | Rotate. Old artifacts are refused, not loaded. Retrain |
| Platform broker keys | Rotate at the broker, update the secret, restart | Kill switch on first; check the broker's activity log |
| Database passwords | `ALTER ROLE`, then update the secret. For the app role: set `APP_DATABASE_PASSWORD` and rerun `migrate` | Same; review `pg_stat_activity` and the logs |

## 8. Organization broker credential compromise
1. An organization owner or admin calls `DELETE /api/v1/orgs/{id}/broker-connections/{cid}`.
   This clears the secret, sets the connection to *revoked*, and is audited.
2. Revoke the key at the broker.
3. Enter the new key with `PUT /api/v1/orgs/{id}/broker-connections`. The
   response shows only the fingerprint.

## 9. Database role setup (existing deployments)
1. Upgrading from a version without the app role: add a URL-safe
   `APP_DATABASE_PASSWORD` to `.env` (for example
   `python -c "import secrets; print(secrets.token_hex(24))"`).
2. Run `ats up -d`. The `migrate` service runs `trading grant-app-role`, and api
   and worker reconnect as `trading_app`.
3. Verify: `ats exec postgres psql -U trading -c "\du trading_app"` should show
   no Superuser and no Bypass RLS.

## 10. Live trading
Never automatic and never part of a deploy or incident fix. Requirements:
- paper validation reviewed (§5);
- the live gate's minimums;
- environment changes by the operator (`TRADING_MODE=live`,
  `LIVE_TRADING_ENABLED=true`, the confirmation phrase, separate live keys);
- an administrator with MFA runs `trading live authorize` for the exact
  configuration hash.

Any configuration change voids the authorization. To stop: kill switch on,
`trading live revoke`, then restart in paper mode.

## 11. Paper account reset is unfinished

New entries and resume are blocked until the pending request completes. This is
intentional; do not start a second request or delete history to make it disappear.

1. Read the error in **Settings → Paper runs and account reset** and inspect
   **Trading activity**. Confirm that you are looking at the paper broker.
2. Check open positions and stop coverage in the broker's paper dashboard.
   Cancelling a protective stop and submitting the close are separate calls:
   if the broker failed between them, a position may be unprotected. Restore
   protection or close it at the paper broker while the market is open, and
   record the intervention. Do not assume that a failed close kept the stop.
3. Resolve the specific cause: wait for the market to open, restore broker/data
   connectivity, review a rejected risk check, or close unsupported external
   fractional/short positions. An uncertain submission must reconcile before
   any new close is attempted.
4. Choose **Retry pending paper reset**, using the same operation and typed
   confirmation. A request already archived resumes its final account check,
   without archiving another run. A kill switch requires separate review and
   is never cleared by reset.
5. After completed status, review the new run's baseline and explicitly resume.
   Cash is unchanged; archived results do not count toward the new validation.

If reconciliation still cannot settle, leave entries paused and investigate.
The [paper reset guide](USER_GUIDE.md#start-a-separate-paper-run) describes the
normal flow.

## 12. First-run setup cannot finish

Start at `/setup` while signed in as an administrator. A missing or unfinished
setup blocks entries and Resume, not existing protective exits or broker stops.
Never delete setup/credential/run rows or loosen risk limits to bypass a refusal.

| Refusal | Action |
|---|---|
| Vault is not persistent | The installation owner must supply the same persistent `CREDENTIAL_ENCRYPTION_KEYS` to API and worker, then restart those services. Do not lose or log the existing key when correcting deployment configuration. |
| Paper credentials rejected | Use keys from Alpaca's paper dashboard. The validator uses only the fixed paper endpoint, never a live fallback. |
| Positions or orders already exist | Review protection in the old and proposed paper accounts. Wait for normal exits or explicitly manage them in the paper broker's dashboard. Connection does not flatten or cancel for you. |
| Account, configuration or version changed | Reload the wizard, review the current account and diff, then retry. Do not blindly retry a stale review. |
| Another operation owns the account | Wait for its reconciliation/cycle/reset to finish. A lost lease fails closed; do not remove shared locks manually. |
| E-mail test not sent | Read its delivery reason. Correct the complete SMTP connection, including optional credentials, then test again. Skipping is explicit and means no e-mail outage alert. |
| Start refuses readiness | Finish required password/MFA and saved choices; check provider routing, pending reset, account reconciliation, kill switch and halts. Acknowledgements alone are not authorization. |

Upgrades with existing positions also preserve exits while setup is unfinished.
Previously unattributed report/account evidence is not guessed or attached to a
newly connected account. Keep it for investigation. See the
[setup walkthrough](USER_GUIDE.md#first-sign-in-on-a-new-install).

## 13. Dashboard evidence or health is missing

Start with **System health**, then **Positions** and **Trade journal**. Health
separates the actual worker heartbeat/provider circuits from those of the API
process. An expired or mismatched leader lease is not a healthy worker, and an
in-process cache cannot prove another process is alive. Infrastructure recovery
is covered in [RUNBOOKS.md](RUNBOOKS.md); do not clear a trading halt merely to
hide a health warning.

An unconfirmed protective stop is a warning, not proof of protection. Compare
the recorded order and reconciliation with the paper broker's dashboard.
Missing prices, exit rules or decision links stay explicitly missing. The
nearest displayed price threshold does not promise that a time-, earnings- or
trend-based exit cannot happen first.

Journal and report views default to the current paper run. Select an archived
label explicitly for older results; they are not added to current validation.
Exports are disabled while their selected scope is loading or has failed.
For routine changes use **Settings**, **Connections**, **Users** and **Account
security**, rather than editing YAML or using the CLI. Broker replacement is a
flat-account/new-run operation, not key rotation with open positions.

## 14. Notifications are missing or partially delivered

Open **Activity → Notifications** and read the channel names and reason.
`sent` means at least one channel accepted the request; another channel can
still have failed. A missing destination or explicit empty event route is
`skipped`; duplicates and hourly limits are `suppressed`.

Use **Connections** to review/replace the complete encrypted destination,
then send its channel-specific test. Private-network URLs, redirects and
non-HTTPS endpoints are deliberately refused. Check the trusted receiver's
public HTTPS address and credentials without copying secret URLs into logs,
chat or tickets. Three failures open only that channel's circuit for five
minutes; other configured channels can still deliver. Reviewed routing is in
**Settings**. A test ignores ordinary event filters/routes but not an open
circuit, and service acceptance does not prove a person read the message.

A dead host cannot send its own outage alert. The independent optional
heartbeat monitor described in [RUNBOOKS.md](RUNBOOKS.md) is still necessary
for that failure mode.

## Live dashboard updates

If the header reports unavailable live updates, automatic polling remains
active; do not pause/restart trading just to repair the browser stream. Reload
once and check the API and TLS reverse proxy. The SSE response at
`/api/v1/events/stream` must keep `Cache-Control: no-store, no-transform` and
`X-Accel-Buffering: no`, without gzip buffering or a short proxy read timeout.
Normal streams close after 55 seconds and reconnect. Too many open tabs can
receive 429; close unused tabs and allow reconnect backoff.

A revoked/expired session must return to sign-in. A green live-update label
only confirms browser/API connectivity, not a healthy worker or broker. For
missed jobs, stale snapshots or unpriced protection, inspect worker runs and
reconciliation separately; never treat missing risk as zero.

## Daily market scanner operations

Run migrations before starting the API/worker. Configure providers and scanner
scope using [DAILY_SCANNER.md](DAILY_SCANNER.md); local stored mode deliberately
reports partial market coverage. Keep all live-trading gates disabled.

Use `trading scanner status`, `trading scanner run`, and
`trading scanner show --run-id ID`. An ordinary manual request reuses the
existing session claim; `trading scanner run --rerun` explicitly appends a run.
The dashboard is `/scanner`. Its manual action requires trader/admin; scanner
settings and abandoned-run recovery require admin.

The existing worker's post-close ingestion slot triggers scanner analysis only
after ingestion finishes. Partial provider results are not relabeled successful.
Inspect `/api/v1/scanner/history`, `/runs/ID/evaluations`, scan audit errors and
provider/feed counts before interpreting missing candidates. A valid complete
scan can publish zero candidates; standards are never lowered to fill 20.

Transient orchestration failures are retryable through the existing worker;
an existing failed/partial session needs explicit rerun after remediation.
For a process-crash run stuck `running`, first confirm the worker is no longer
executing it. After `abandoned_after_hours` (default 24), an admin may
`POST /api/v1/scanner/runs/ID/recover`, then explicitly rerun. Recovery does not
silently steal a lease or erase history.

Scanner completion/failure, coverage, ranking-change and risk-calculation events
use existing email configuration and notification deduplication. Inspect stored
notifications and delivery errors; SMTP has not been externally exercised here.
See [SCANNER_VALIDATION.md](SCANNER_VALIDATION.md) for remaining external
acceptance. No scanner operation authorizes or submits an order.
