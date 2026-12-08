# Runbooks

Index and trading/security/model procedures: [RUNBOOK.md](RUNBOOK.md).

Operating procedures for the production deployment
(`docker/docker-compose.yml` + `docker/docker-compose.prod.yml`). Commands below
assume this alias, run from the repository root:

```bash
alias ats='docker compose --env-file .env -f docker/docker-compose.yml -f docker/docker-compose.prod.yml --profile trading'
# CLI inside the API container:  ats exec api trading <command>
```

**First rule in any incident: if in doubt, turn the kill switch on.** It blocks
every new entry at once; protective stops already at the broker keep working.

```bash
ats exec api trading risk kill-switch on --reason "what happened"
```

Turning it off requires an administrator, a reason and typing `RESUME TRADING`
(dashboard: Risk page; CLI: `trading risk kill-switch off --reason ...`).

---

## Deployment

On a home server (an Intel NUC or similar), follow
[DEPLOYMENT_NUC.md](DEPLOYMENT_NUC.md) instead: it covers the operating system,
private access over Tailscale, and updates with `scripts/deploy-nuc.sh`.

1. Host: Docker with Compose v2.24 or newer, ports 80 and 443 reachable for the
   certificate, a DNS name pointing at the host.
2. `cp .env.example .env` and set at least: `POSTGRES_PASSWORD`, `JWT_SECRET` and
   `MODEL_SIGNING_KEY` (32+ random characters each, e.g.
   `python -c "import secrets; print(secrets.token_urlsafe(48))"`),
   `CREDENTIAL_ENCRYPTION_KEYS` (a Fernet key, see `.env.example`),
   `APP_DATABASE_PASSWORD` (URL-safe, e.g. `secrets.token_hex(24)`; the api and
   worker connect with it as the least-privilege role `trading_app`),
   `ENVIRONMENT=production`, `ATS_DOMAIN`, `METRICS_TOKEN`, `BROKER` and its
   paper keys, `SMTP_*` and `NOTIFY_EMAIL_TO`. Keep `.env` mode `0600`.
3. Secrets read from files (`docker/secrets/`, git-ignored; readable by the
   container users, e.g. mode `0444` on a host only you log into):
   - `metrics_token`: the same value as `METRICS_TOKEN`;
   - `backup_passphrase`: a long random passphrase. **Store a copy outside the
     host**: without it the backups cannot be read;
   - `alertmanager_smtp_password`: the mail password for Alertmanager.
4. `cp docker/monitoring/alertmanager.example.yml docker/monitoring/alertmanager.yml`
   and fill in addresses and the mail server.
5. `ats up -d --build`, then **at once** sign in at `https://<ATS_DOMAIN>` as the
   default administrator (`admin` / `ChangeMe-Admin-1!`,
   [SETUP.md](SETUP.md#first-sign-in-the-default-administrator)) and choose a new
   password: until then, anyone who reaches the site could. Production requires an
   MFA session for administrator actions (`REQUIRE_ADMIN_MFA=true`): sign in,
   enrol (`POST /api/v1/auth/mfa/setup`, then `/auth/mfa/enable` with a code)
   and sign in again with the code.
6. Check: `https://<ATS_DOMAIN>` (sign in), `ats exec api trading config-check`,
   `ats exec api trading notify test`, `ats logs backup` (first backup written),
   and that Prometheus shows the target up
   (`ats exec prometheus wget -qO- localhost:9090/api/v1/targets`).

Paper mode is the default. Nothing in this procedure enables live trading; see
[Live trading](#live-trading).

## Upgrade

1. Read the release's ROADMAP report for migrations and configuration changes.
2. Take a backup: `ats exec backup backup.sh /backups` (prints the archive path).
3. Pick a quiet time (outside 09:30–16:00 New York time on trading days); the
   worker finishes an in-flight cycle on SIGTERM (2-minute grace period).
4. `git pull && ats up -d --build`. The `migrate` service applies migrations
   (and refreshes the `trading_app` role) before the API and worker start; if
   it fails, they do not start. Upgrading to the version that introduced the
   app role: set `APP_DATABASE_PASSWORD` first (RUNBOOK.md §9).
5. Check `ats ps`, `/ready`, the dashboard, and `ats exec api trading trade status`.

Rollback: stop the stack, check out the previous version, restore the backup
taken in step 2 (migrations are not run backwards automatically), start again.

## Backups and restore

Backups run in the `backup` service at start and every `BACKUP_INTERVAL_HOURS`
(default 24) into `BACKUP_HOST_DIR` (default `docker/backups`), encrypted with the
passphrase, each with a `.sha256` file; archives older than `BACKUP_KEEP_DAYS`
(default 14) are deleted. Each archive holds the database dump (including
trained models, which are stored in the database), the simulated broker's
account file and a manifest of checksums.

Restore with the same PostgreSQL major version or newer than the one that made
the dump: `restore.sh` refuses an archive made by a newer `pg_dump` than the
target server (such dumps contain settings the older server rejects).

**Copy backups off the host** (e.g. a nightly `rsync`/object-storage sync of
`BACKUP_HOST_DIR`). A backup on the same disk does not survive the disk.

**Test a restore** at least monthly, into a scratch database, not production:

```bash
ats exec postgres createdb -U trading restore_check
ats exec -e DATABASE_URL=postgresql://trading:$POSTGRES_PASSWORD@postgres:5432/restore_check \
  backup restore.sh /backups/<archive>.tar.gpg --yes
ats exec postgres dropdb -U trading restore_check
```

**Restore production** (data loss since the backup is permanent; journal state
after the backup must be reconciled with the broker):

1. Kill switch on (if the API is up). `ats stop worker api frontend`.
2. `ats exec backup restore.sh /backups/<archive>` and type the database name.
   The script checks the archive checksum and the manifest before it touches
   the database and restores in one transaction (any error changes nothing).
3. `ats start api frontend`. **Before starting the worker**, run
   `ats exec api trading trade reconcile`: orders placed or filled after the
   backup are reported as discrepancies. Resolve them (see
   [Reconciliation discrepancies](#reconciliation-discrepancies)), then
   `ats start worker` and turn the kill switch off.

## Kill switch and halts

* **Kill switch on** (alert `ATSKillSwitchActive`): someone turned it on. The
  reason and who are on the Risk page and in `trading risk status`. Leave it on
  until the cause is understood.
* **Automatic halt** (alert `ATSTradingHalted`, e-mail `risk_breach`): the daily
  loss or drawdown limit was reached. New entries are blocked; exits work.
  Check the account (`trading trade account`), the trades of the day and whether
  the loss is real (not a bad price or a broker glitch). Only an administrator
  can reset it (`trading risk reset-halt` or the Risk page), with a reason.
  Limits are not changed to make a halt go away: a limit change is a config
  edit, reviewed and restarted, and recorded by its config hash.

## Broker unavailable

Alert `ATSReconciliationFailing`, e-mail `broker_failure`.

1. Check the broker's status page and `ats logs worker --tail 100`.
2. Protective stops live at the broker, so open positions stay protected while
   this system cannot reach it. New entries do not go out: each cycle starts
   with a reconciliation and stops when it fails.
3. If the outage lasts or positions look wrong at the broker's own website,
   turn the kill switch on. After recovery, run `trading trade reconcile` and
   read the result before turning it off.

## Reconciliation discrepancies

Alert `ATSReconciliationDiscrepancies` / `ATSUnsettledOrders`, e-mail
`reconciliation`. New entries in the affected symbol are blocked automatically
(all symbols for an account-level discrepancy).

1. `trading trade reconciliations` and the latest one in detail: what disagrees.
2. Compare with the broker's website. Typical causes: an order placed by hand
   at the broker, a partial fill, a stop leg canceled at the broker, an order
   whose submission timed out (`unknown`; settled automatically within
   `unknown_order_grace_seconds` when the broker answers).
3. Fix the cause at the broker (e.g. close a position placed by hand, or put
   back a missing stop), then `trading trade reconcile` until it is clean.

## Database unavailable

Alert `ATSDatabaseDown`; `/ready` answers 503. The API cannot authenticate or
record anything, and the worker cannot run cycles (nothing is sent to the broker
without a write-ahead journal entry). Check `ats logs postgres`, disk space
(`df -h`), and memory. Restart with `ats restart postgres`. If the data is
damaged, [restore](#backups-and-restore).

## Redis unavailable

Alert `ATSCacheDown`. Caching degrades to misses and login throttling is off
(the account lock still applies). The worker's leader lock fails closed: **no
trading jobs run** while Redis is down. `ats restart redis`; nothing in Redis
needs to be restored.

## API or worker down

Alerts `ATSApiDown`, `ATSWorkerStalled`, `ATSHighErrorRate`.
`ats ps`, `ats logs api|worker --tail 200`. Common causes: a configuration error
at startup (the message names the setting), the database or Redis (above), the
memory limit (`docker inspect` shows `OOMKilled`). `ATSWorkerStalled` also fires
on exchange holidays; silence it in Alertmanager for those days.

## Notifications failing

Alert `ATSNotificationsFailing`; dashboard Activity → Notifications shows
`failed` with the SMTP error. `trading notify status` shows whether delivery is
paused (circuit open, retried after 5 minutes). Fix the mail settings, restart
the API and worker, and `trading notify test`. Events were still stored and
logged while mail was down; review them on the dashboard.

## Suspected credential leak

1. Kill switch on.
2. Rotate at the source: broker keys (Alpaca dashboard), data-provider keys,
   SMTP password. Put the new values in `.env` / `docker/secrets/`.
3. `JWT_SECRET`: rotating it signs every user out. `METRICS_TOKEN`: update
   `docker/secrets/metrics_token` too.
4. `MODEL_SIGNING_KEY`: rotating it makes stored models unloadable (they are
   refused, not trusted); retrain or keep the old key until replaced.
5. `ats up -d` to restart with the new values. Review the audit log
   (`GET /api/v1/audit`, admin) for logins and actions you do not recognize;
   deactivate unknown users.

## Live trading

Never part of an incident fix. Enabling it requires, deliberately and in this
order: the paper track record minimums, `TRADING_MODE=live`,
`LIVE_TRADING_ENABLED=true`, the confirmation phrase, separate live keys, and an
administrator's `trading live authorize` for the exact config. Alert
`ATSLiveTradingEnabled` fires whenever the API runs with the live setting.
To stop live trading at once: kill switch on, then `trading live revoke`, then
restart in paper mode. Details: [EXECUTION.md](EXECUTION.md#live-trading).
