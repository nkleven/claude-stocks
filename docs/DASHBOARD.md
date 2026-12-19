# Dashboard and notifications

For step-by-step use of the dashboard, see the [user guide](USER_GUIDE.md).

## Dashboard

A Next.js + TypeScript app in `frontend/`. The browser talks only to the Next.js
server, which forwards `/api/*` to the backend (`BACKEND_URL`), so the backend
can stay on a private network and no CORS is needed. It is a client of the
existing API: every figure comes from an API endpoint and every permission is
enforced by the backend, not the page.

| Page | Shows |
|---|---|
| Autopilot | paper state and pause/resume, next job, today's jobs and retries, run-scoped KPIs, equity against SPY with drawdown, explained fills and operational alerts |
| Positions | reconciled holdings, actual recorded working protection, entry/target/trailing plans, R multiple, days held, nearest price rule and daily mini chart/table |
| Journal | symbol/strategy/status/date filters; explicit archived run selection; expandable scanner, signal, all risk checks, orders/fills and exit; current filtered page CSV |
| AI analysis | advisory lookup; default-off paper lifecycle status; model validation/comparison/history review; reasoned admin approval/promotion and one-click expected-champion rollback; detected events |
| Trading activity | trades, orders, reconciliations, notifications (filter by delivery status), worker runs |
| Strategies | after-cost paper evidence and separate simulator practice, auto-bench state, reviewed enable/disable, human bench resume and historical backtests |
| Market regime | descriptive scores/reasons, effective entry/exposure rule, explicit disabled-gate state and recorded history |
| Paper validation | every criterion's observed/required evidence; simulator results excluded |
| System health | exact-lease worker heartbeat, worker/API provider circuits labeled separately, reconciliation clean rate, daily freshness and failed jobs |
| Reports | stored daily reports and weekly/monthly summaries; exact JSON download |
| Audit log (admin) | read-only actor/action-filtered audit history |
| Users (admin) | reasoned first-password-change invitations, unlocks and role changes with session revocation |
| Connections (admin) | encrypted provider/e-mail replacement; reviewed flat broker activation starts a separate run, not an open-position key rotation |
| Account security / Glossary / Help | own password/MFA/recovery codes, accessible term definitions and normal-user recovery guidance |
| Risk | kill switch, halt, entries allowed, daily loss, drawdown, exposure; limits in force; recent risk decisions; controls |
| Settings | reviewed paper profiles, tighten-only limits, strategies, universe, hours and notification filters; version history and rollback; typed paper reset; notification test (admin) |

**What it can change.** Only the controls the API already allows each role:

- A trader can pause/resume paper entries and turn the kill switch **on** (with a reason).
- An administrator can turn it **off** or reset an automatic halt, with a reason
  and the typed phrase `RESUME TRADING`; the API also requires `confirm: true`.
- An administrator can manage users, complete setup, review and save paper settings inside
  the ceilings, roll back through the same validation, reset a paper run with
  typed confirmation, and send a test notification.

None of these controls changes the trading mode or grants live authorization.
Every order still needs the risk engine's sealed approval. Pause preserves
managed exits and existing broker protective stops; Resume cannot clear a
halt or kill switch.

**Sign-in.** Users are the backend's users. A new install has one, the default
administrator ([SETUP.md](SETUP.md#first-sign-in-the-default-administrator)),
whose first sign-in opens the resumable **Setup** wizard, beginning with a new
password. **Account security** in the header changes your own password and
manages your passkeys, authenticator app (set up by scanning a QR code) and
recovery codes. The access
credential is held only in a host-only `Secure`, httpOnly, `SameSite=Strict`
session cookie; JavaScript receives non-sensitive account metadata, never a JWT.
No authentication is stored in browser storage. Mutations require a signed,
session-bound CSRF header. Reloading restores the session from the server; a 401
signs the user out. Signing out revokes all of that user's sessions.
The sign-in form accepts either a current authenticator code or a saved
one-use recovery code when MFA is enabled. **Sign in with a passkey** signs in
without a username or password (WebAuthn with user verification; it counts as
two-factor). Passkeys need `localhost` or an HTTPS host name: on an IP address the
page explains this instead of offering the button.

Remote access requires HTTPS. Cookies are always Secure: do not access the
dashboard through a plain-HTTP LAN address. Use HTTPS for that address or a local
loopback development origin. Migration 0020 revokes all pre-migration tokens.

**Security headers.** A Content-Security-Policy with a fresh nonce per page
request (`src/proxy.ts`): only scripts carrying the nonce, and scripts they load,
run, so injected markup (e.g. an `onerror` handler) does not; `connect-src
'self'`, `frame-ancestors 'none'`, `object-src 'none'`. Style attributes are
allowed (React `style` props). Plus `X-Frame-Options: DENY`, `nosniff`,
`Referrer-Policy: no-referrer`, no `X-Powered-By`; HSTS is added by the TLS proxy
in production. Pages are rendered per request because of the nonce.

**Figures.** Missing values show as "—", never as zero. Win rates are shown
with their sample size. Paper results are labelled as simulated fills, model
outputs as estimates, backtests on synthetic data as synthetic. The footer of
every page says that nothing shown is investment advice.

### Control-center evidence and live updates

`GET /api/v1/autopilot/overview` is a stored-only read model. It never calls a
broker or provider or writes an audit event. Account figures, fills and chart
points belong to the current explicit paper run and broker; archived,
unattributed and future snapshots are excluded. Operational warning/critical
alerts are mode-wide. Simulator trades never count toward paper validation.

SPY uses adjusted daily bars available at each snapshot and the last completed
exchange session. Missing baseline/history stays missing: the chart never
rebases later or fills benchmark gaps. Equity P&L is not cash-flow-adjusted.
Open risk includes known stop risk and pending entries; uncertain protection
counts full position value, while unpriced/uncertain totals show missing, not
zero. The chart supports hover, keyboard focus and a data table.

The authenticated `/api/v1/events/stream` sends revision-only SSE invalidations,
not account values or credentials. Streams recheck session revocation, expire
after 55 seconds and reconnect with backoff; per-process capacity is bounded.
`Cache-Control: no-store, no-transform` and `X-Accel-Buffering: no` prevent
compression/proxy buffering. Refreshing read views refetch on invalidation;
their usual polling resumes during outages. Static settings forms are not
invalidated, preserving unsaved edits. See the [runbook](RUNBOOK.md#live-dashboard-updates)
if the header stays in polling mode.

### Operator evidence and browser acceptance

The authenticated `/api/v1/operator/{positions,journal,health}` read models
never contact a broker/provider or mutate account/risk state. Journal rows and
their full decision chains belong to one explicit run and broker; an archive
must be selected deliberately. A recorded entry-stop plan, pending submission,
cancellation or unknown order state never counts as confirmed protection.
Mini charts use stored daily closes, not current quotes. The closest rule is
the nearest **price** threshold, not a prediction: time, trend, earnings and
regime can exit earlier. Missing or ambiguous trade links stay missing.

Health reports require recent leader progress **and the exact current lease**.
A newer leader cannot inherit an old report's green status. Reports include
only a fingerprint of an ephemeral lease, never its raw token; neither is
exposed by the API. Memory cache cannot establish another process's health.
Provider circuits are reported from the worker and API separately; neither is
a fresh network probe. Unknown is never presented as healthy.

Navigation keeps frequent controls visible and groups the rest under **More
pages**. Light/dark/device selection stores only a non-sensitive theme
preference. Term definitions open with keyboard-accessible disclosures; chart
data also has tables. Text/status token pairs are checked against 4.5:1 AA
contrast; this is not a claim of a complete external accessibility audit.

`npm run e2e -- --trace off` builds and serves the production dashboard with
isolated loopback ports and a migrated temporary database, encrypted vault and
persistent local simulator. It completes/resumes fresh setup, forces a real
risk-approved cycle through the authenticated API, checks duplicate prevention,
confirmed stops and journal evidence, then exercises operator controls.
Only advisory strategy output is fixed; this is synthetic software acceptance,
not an Alpaca or SMTP test. The runner stops only its own processes. CI uses
`--trace off`; screenshots and video are also disabled.

### Running it

```bash
cd frontend
npm ci                     # .npmrc sets legacy-peer-deps (see below)
BACKEND_URL=http://127.0.0.1:8000 npm run build
npm start                  # http://127.0.0.1:3000
npm run dev                # development server with hot reload
npm run typecheck && npm test
npx playwright install chromium
npm run e2e -- --trace off   # isolated synthetic production-browser journey
```

`BACKEND_URL` is read when the app is **built** (Next.js fixes rewrites at build
time), default `http://127.0.0.1:8000`. With Docker Compose the `frontend`
service is built with `BACKEND_URL=http://api:8000` and published on
`127.0.0.1:3000`. Put a TLS reverse proxy in front for remote access, as for the
API.

`legacy-peer-deps`: npm 10 failed to resolve the vitest dev dependencies with
an internal error; the setting only relaxes peer-dependency resolution for the
dev toolchain. The lockfile pins every version.

## Notifications

Operational events are recorded in the `notifications` table and delivered
through configured e-mail/webhook channels. Every decision is also audited;
every event is logged without its secret connection details.

| Kind | Default severity | Raised when |
|---|---|---|
| `opportunity` | info | a trading cycle produced proposals (each with its risk decision and order status) |
| `order_executed` | info | reconciliation sees an entry filled (a trade opened) or an exit without stop/target |
| `stop_loss_hit` | warning | a trade closed at its stop (with realized P&L when the exit price is known) |
| `target_hit` | info | a trade closed at its target |
| `daily_summary` | info | the daily report was generated |
| `risk_breach` | critical | an automatic halt tripped (daily loss, drawdown); warning when a halt is reset |
| `emergency_shutdown` | critical | the kill switch was turned on; warning when turned off |
| `broker_failure` | critical | reconciliation could not reach the broker |
| `provider_failure` | warning | data ingestion failed or was incomplete |
| `reconciliation` | warning (critical if any critical discrepancy) | reconciliation found discrepancies |
| `job_failure` | warning | another worker job failed |
| `live_gate` | critical | live trading was authorized; warning when revoked |
| `test` | info | `trading notify test` or the dashboard button |

**Routing** (**Settings → Notification routing**, over YAML defaults), in order:

1. `enabled: false`, a kind in `disabled_kinds`, or below `min_severity` →
   stored as `skipped` (test messages ignore these filters).
2. No configured channel selected by that event's route → `skipped`. A missing
   override retains every configured channel; an empty selection delivers none.
3. The same de-duplication key already sent within `dedup_minutes` →
   `suppressed` (e.g. one e-mail per broker outage, not one per minute).
4. More than `max_per_hour` non-critical messages sent in the last hour →
   `suppressed`. Critical messages are never rate limited.
5. Otherwise sent: `sent` if a channel accepted it, else `failed` with the error.
   Partial delivery retains successful channel names and the failed-channel
   reason. After 3 consecutive failures that channel pauses for 5 minutes;
   another healthy channel remains usable.

Sending never raises into the caller: a notification problem cannot stop a
trading cycle, a reconciliation or a kill switch. Titles, bodies and nested details are redacted
of known secrets before they are stored or sent.

### Connecting e-mail

Use **Setup → Notifications** or **Connections → E-mail delivery**. Enter the
SMTP host, TLS option/port, sender, recipients and, if required, both username
and password. Save the complete encrypted replacement, then send a test.
Plaintext is allowed only for a localhost relay. Saved vault values override
legacy deployment defaults and hot-load without restarting.

### Connecting a webhook

Open **Webhook delivery** in the same notification form. The URL itself is a
secret. Choose Slack incoming webhook, Discord incoming webhook, ntfy topic
(plain text), Pushover (application token/user key), or generic JSON containing
`kind`, `severity`, `mode`, `title`, `body` and `details`. Optional authorization
is a complete header value, for example `Bearer ...`. Only use destination-
specific credentials, never broker/provider/SMTP keys.

The receiver gets account/trade summaries: choose a trusted destination.
Only public HTTPS on port 443 is supported. Every delivery rechecks all DNS
results and pins the chosen address with the original TLS hostname; redirects,
ambient proxies and local/private/metadata/translated addresses are refused.
Native message-size limits show a truncation notice; full digests remain in
Reports. Discord mentions are disabled. Sending is paper-only.

API: `GET /api/v1/notifications` (viewer; filters `kind`, `status`,
`severity`), `GET /api/v1/notifications/status` (viewer),
`POST /api/v1/notifications/test` (admin).
`GET /api/v1/notifications/webhook` returns only version/configuration/format;
admin-only `POST` replaces or clears the vault connection with actor, reason
and expected version. Status includes per-process channel circuits and routes.

### Limitations

- Real SMTP and native webhook delivery have not been verified here. Tests use
  fake SMTP and pinned mock HTTP transports, including refusals and redaction.
  Use the browser test buttons after configuring your destinations.
- "Sent" means at least one service accepted the message, not human receipt.
  Check channel names and the reason for partial failures.
- Notifications are emitted by the process that observed the event; with the
  worker and the API both running, each records its own events.
