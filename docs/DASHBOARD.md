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
| AI analysis | symbol lookup (production model prediction with its meaning, calibration, warnings and feature contributions; news sentiment); model registry; detected events |
| Trading activity | trades, orders, reconciliations, notifications (filter by delivery status), worker runs |
| Strategies | realized results per strategy with sample sizes, backtests (synthetic runs flagged), strategy list |
| Risk | kill switch, halt, entries allowed, daily loss, drawdown, exposure; limits in force; recent risk decisions; controls |
| Settings | reviewed paper profiles, tighten-only limits, strategies, universe, hours and notification filters; version history and rollback; typed paper reset; notification test (admin) |

**What it can change.** Only the controls the API already allows each role:

- A trader can pause/resume paper entries and turn the kill switch **on** (with a reason).
- An administrator can turn it **off** or reset an automatic halt, with a reason
  and the typed phrase `RESUME TRADING`; the API also requires `confirm: true`.
- An administrator can complete setup, review and save paper settings inside
  the ceilings, roll back through the same validation, reset a paper run with
  typed confirmation, and send a test notification.

None of these controls changes the trading mode or grants live authorization.
Every order still needs the risk engine's sealed approval. Pause preserves
managed exits and existing broker protective stops; Resume cannot clear a
halt or kill switch.

**Sign-in.** Users are the backend's users. A new install has one, the default
administrator ([SETUP.md](SETUP.md#first-sign-in-the-default-administrator)),
whose first sign-in opens the resumable **Setup** wizard, beginning with a new
password. **Change password** in the header changes your own. The access
credential is held only in a host-only `Secure`, httpOnly, `SameSite=Strict`
session cookie; JavaScript receives non-sensitive account metadata, never a JWT.
No authentication is stored in browser storage. Mutations require a signed,
session-bound CSRF header. Reloading restores the session from the server; a 401
signs the user out. Signing out revokes all of that user's sessions.
The sign-in form accepts either a current authenticator code or a saved
one-use recovery code when MFA is enabled.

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

### Running it

```bash
cd frontend
npm ci                     # .npmrc sets legacy-peer-deps (see below)
BACKEND_URL=http://127.0.0.1:8000 npm run build
npm start                  # http://127.0.0.1:3000
npm run dev                # development server with hot reload
npm run typecheck && npm test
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

Operational events are recorded in the `notifications` table and, when e-mail
is configured, sent by e-mail. Every event is also written to the log.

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

**Routing** (`notifications:` in `config/trading.yaml`), in order:

1. `enabled: false`, a kind in `disabled_kinds`, or below `min_severity` →
   stored as `skipped` (test messages ignore these filters).
2. No delivery channel (SMTP not configured) → `skipped`.
3. The same de-duplication key already sent within `dedup_minutes` →
   `suppressed` (e.g. one e-mail per broker outage, not one per minute).
4. More than `max_per_hour` non-critical messages sent in the last hour →
   `suppressed`. Critical messages are never rate limited.
5. Otherwise sent: `sent` if a channel accepted it, else `failed` with the error.
   After 3 consecutive failures delivery pauses for 5 minutes (circuit breaker)
   so a dead mail server does not slow the worker down.

Sending never raises into the caller: a notification problem cannot stop a
trading cycle, a reconciliation or a kill switch. Titles and bodies are redacted
of known secrets before they are stored or sent.

### Connecting e-mail

Set in `.env` (any SMTP server or provider that offers SMTP):

```
SMTP_HOST=smtp.example.com
SMTP_PORT=587
SMTP_SECURITY=starttls        # starttls (587) | ssl (465) | none (localhost relay only)
SMTP_USERNAME=...             # both or neither
SMTP_PASSWORD=...
SMTP_FROM=ats@example.com
NOTIFY_EMAIL_TO=ops@example.com, you@example.com
```

Invalid combinations stop the process at startup (no sender or recipients, a
malformed address, plaintext to a remote server, a username without a password).
The password is a `SecretStr`, redacted from logs. Then:

```bash
trading notify status         # settings, channels, circuit state
trading notify test           # sends a test message; exit code 1 unless sent
trading notify list --status failed
```

API: `GET /api/v1/notifications` (viewer; filters `kind`, `status`,
`severity`), `GET /api/v1/notifications/status` (viewer),
`POST /api/v1/notifications/test` (admin).

### Limitations

- Delivery to a real SMTP server has not been tested from this environment
  (outbound mail is blocked); the e-mail channel is tested against a fake SMTP
  client. Run `trading notify test` after configuring it.
- E-mail is the only delivery channel. Messages are plain text.
- "Sent" means the SMTP server accepted the message, not that it arrived.
- Notifications are emitted by the process that observed the event; with the
  worker and the API both running, each records its own events.
