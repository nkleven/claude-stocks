# Setup and Operations

## Requirements

* Python 3.12+ (developed and tested on 3.13)
* PostgreSQL 14+ (tested on 16) — SQLite works for tests and quick local trials
* Redis 6+ (tested on 7) — optional for a single process; required for multiple
  API replicas or workers (shared cache, locks, job status)
* Docker 24+ with Compose v2.24+ for the containerized stack

On Windows, verify `python3 --version` (or use `py` in place of `python3`).
If Python is installed but the command opens the Microsoft Store or reports
"Python was not found", ensure the Python command directory appears before
`%LOCALAPPDATA%\Microsoft\WindowsApps` in your user `PATH`. With Python Install
Manager, the command directory is `%LOCALAPPDATA%\Python\bin`. Restart VS Code
and your terminals after changing `PATH`.

### Windows without Docker Desktop

Docker Engine and Compose can run inside an Ubuntu WSL 2 distribution without
Docker Desktop. Install Ubuntu 24.04 using `wsl --install -d Ubuntu-24.04`,
then in the Ubuntu terminal install the Ubuntu packages:

```bash
sudo apt update
sudo apt install docker.io docker-compose-v2 docker-buildx
sudo systemctl enable --now docker
sudo docker version
sudo docker compose version
```

From PowerShell, open Ubuntu in the existing checkout (replace the path):

```powershell
wsl -d Ubuntu-24.04 --cd C:\path\to\claude-stocks
```

Verify that `docker version` reports a **Linux** client and a running server.
Run the Compose commands below from the Ubuntu terminal, using `sudo docker
compose` unless your Linux user has Docker access. Membership in the Docker
group grants root-equivalent privileges. Some noninteractive WSL installations
default to root; in that case omit `sudo` and configure a non-root user for
day-to-day use.

The WSL Engine has its own images and volumes; it does not automatically use
Docker Desktop data. Before switching an existing installation, take and
restore a verified backup and preserve the existing vault and signing keys.
Do not run two workers against the same broker account. Starting Ubuntu starts
its enabled Docker service; Windows reboot alone does not guarantee that the
WSL distribution or the trading stack has started.

The separate WSL Containers `wslc` CLI is not a drop-in Compose replacement.

## Option A: Docker Compose (recommended)

```bash
python3 scripts/init_env.py
# Creates .env from .env.example and generates POSTGRES_PASSWORD, APP_DATABASE_PASSWORD,
# JWT_SECRET, MODEL_SIGNING_KEY and the CREDENTIAL_ENCRYPTION_KEYS vault key. Values that
# are already set are never changed. Back up CREDENTIAL_ENCRYPTION_KEYS: API and worker
# share it, and without it saved broker/provider keys cannot be decrypted.
# (Manual alternative: cp .env.example .env and generate each value yourself, e.g.
#  python -c "import secrets; print(secrets.token_urlsafe(48))")

docker compose --env-file .env -f docker/docker-compose.yml up -d --build
curl http://127.0.0.1:8000/ready
```

The API, migration, and worker images use separate tags to allow parallel
builds. After backend changes, rebuild all three with the full command above.

Then open the dashboard at http://127.0.0.1:3000 and sign in as the default
administrator ([First sign-in](#first-sign-in-the-default-administrator)). The
[how it works](HOW_IT_WORKS.md) guide walks through the wizard and the first session.

The stack runs PostgreSQL, Redis, a one-shot `migrate` service, the paper worker,
the dashboard and the API (bound to
`127.0.0.1:8000`; put a TLS reverse proxy in front for remote access). The image runs
as a non-root user with `ENVIRONMENT=production`, which refuses to start without
`JWT_SECRET` and `MODEL_SIGNING_KEY`. Browser credential storage also requires
the persistent vault key. Keep its backup separate from encrypted database
backups; losing it makes saved credentials and MFA seeds unrecoverable.
Broker/provider/SMTP credentials can be saved through `/setup`, without
restarting the API or worker. Any advanced CLI command can be run in the container:

```bash
docker compose --env-file .env -f docker/docker-compose.yml run --rm api ingest bars --symbols SPY,AAPL
```

`ATS_ENV_FILE=/abs/path` selects a different env file for the containers.

If the Alpaca paper account you connect during setup already holds positions or
working orders, the wizard lists them and asks for a separate typed approval before
it cancels the orders and closes the positions through Alpaca's paper API. It does
this only while the US market is open and never for the account an active paper run
is using. Without your approval nothing is closed.

### Package downloads fail during Docker builds

If `pip wheel` or `npm ci` fails with `SSLV3_ALERT_HANDSHAKE_FAILURE`, the TLS
handshake to the download server failed. This is not a database or application
error. In particular, access to `pypi.org` does not prove that downloads from
`files.pythonhosted.org` work. Test the failing URL with `curl.exe -I` from
Windows and from the build network to help isolate firewall/proxy restrictions.
Allow the download host through your network controls, or use an approved
package mirror. Docker builds do not inherit the host's package-manager
configuration (`pip config list`, `npm config get registry`). The base Compose
file passes these registry settings into the builds:

```powershell
$env:PIP_INDEX_URL = 'https://mirror.example/pypi/simple/'
# Optional, only if npm downloads also require a mirror:
# $env:NPM_CONFIG_REGISTRY = 'https://mirror.example/npm/'
docker compose --env-file .env -f docker\docker-compose.yml up -d --build
```

Replace the example URL with your approved mirror. Set `PIP_INDEX_URL` and,
if needed, `NPM_CONFIG_REGISTRY` in the repository-root `.env` to reuse them
across terminals. Unset or empty settings default to the public registries.
The optional `docker/docker-compose.mirror.yml` overlay remains supported;
it requires an explicit `PIP_INDEX_URL`.

An npm mirror must carry the versions pinned in `frontend/package-lock.json`. If
`npm ci` reports `404 ... is not in this registry`, the mirror has not synced
that release yet: retry later, or start the backend without the dashboard with
`up -d --build api worker`. If the error instead reports certificate verification
failure behind a TLS-intercepting proxy, pass its CA bundle as a build secret
(`docker build --secret id=pip_ca,src=/path/to/ca.crt
-f docker/Dockerfile .`; `npm_ca` for `docker/frontend.Dockerfile`). Do not
disable TLS verification.

## Option B: local development

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"

# PostgreSQL: create a role and database (example)
sudo -u postgres psql -c "CREATE USER trading WITH PASSWORD 'trading';"
sudo -u postgres createdb -O trading trading

cp .env.example .env              # adjust DATABASE_URL / REDIS_URL, add provider keys
trading init-db                   # apply migrations; creates the default administrator
trading config-check
trading serve                     # http://127.0.0.1:8000/docs

# the dashboard (another terminal; Node.js 22)
cd frontend && npm ci && npm run build && npm start   # http://127.0.0.1:3000
```

Dashboard pages, its controls and e-mail notifications (`SMTP_*`,
`NOTIFY_EMAIL_TO`, `notifications:` in `config/trading.yaml`):
[DASHBOARD.md](DASHBOARD.md).

## First sign-in: the default administrator

On a database with no users, `trading init-db` (the `migrate` service in Docker)
creates one administrator with a fixed, documented password:

| Username | Password |
|---|---|
| `admin` | `ChangeMe-Admin-1!` |

The first admin sign-in opens the resumable **Set up paper autopilot** wizard at
`/setup`, beginning with a required new password. Follow its password, MFA,
paper-account, provider, e-mail, risk, strategy and review steps
([walkthrough](USER_GUIDE.md#first-sign-in-on-a-new-install)). The worker waits
for verified setup; it never replaces missing Alpaca credentials with a simulator.
Other accounts with a required password change still use **Choose a new password**.
The API answers protected requests except
`POST /api/v1/auth/password`, `GET /api/v1/auth/me`, `GET /api/v1/auth/session` and
`POST /api/v1/auth/logout`, `POST /api/v1/auth/logout-all` and read-only `GET /api/v1/setup`
with 403 `password_change_required` until it is
changed. The new password follows the usual rules (below) and can never be the
default again; changing it signs out every other session of the account.

```bash
# the same through the API
curl -s -X POST http://127.0.0.1:8000/api/v1/auth/token   --data-urlencode username=admin --data-urlencode 'password=ChangeMe-Admin-1!'
curl -s -X POST http://127.0.0.1:8000/api/v1/auth/password   -H "Authorization: Bearer <token>" -H "Content-Type: application/json"   -d '{"current_password": "ChangeMe-Admin-1!", "new_password": "<your new password>"}'
```

Anyone who reaches the API before you can sign in with the default and choose
the password themselves, so change it straight after the first start, before the
service is reachable by anyone else. `init-db` never touches an existing user
base: on a database that already has users, nothing is created or reset. Any
user can change their own password later from **Change password** in the
dashboard header.

## Configuration

* **Secrets and deployment settings**: environment variables / `.env`
  (see `.env.example`). Never commit `.env`.
* **Trading rules**: `config/trading.yaml` — universe, provider routing, data-quality
  thresholds, risk limits, schedule, paper-trading minimums, strategy switches and
  parameters ([STRATEGIES.md](STRATEGIES.md)), backtest costs and walk-forward
  rules ([BACKTESTING.md](BACKTESTING.md#configuration)). Unknown keys and
  out-of-bounds values stop the process at startup. The file's SHA-256 is recorded in
  the audit log at every start (`system.started`), so every period of operation can be
  tied to the exact rules in force.

### Trading modes and the live-trading gate

`TRADING_MODE` is `paper` by default. `backtest` is used by backtesting jobs.
`live` is refused at startup unless **both** are set:

```
LIVE_TRADING_ENABLED=true
LIVE_TRADING_CONFIRMATION=I UNDERSTAND LIVE TRADING USES REAL MONEY
```

Live trading additionally requires `BROKER=alpaca`, separate live keys
(`ALPACA_LIVE_API_KEY_ID` / `ALPACA_LIVE_API_SECRET_KEY`), and an administrator's
authorization (`trading live authorize`) for the exact trading config in force,
which is granted only with a paper record meeting `paper_trading.min_trading_days`
and `min_closed_trades`. The system never switches from paper to live on its own.
Details: [EXECUTION.md](EXECUTION.md#live-trading).

### Paper trading

Set `BROKER=simulated` (no keys; set `SIMULATED_BROKER_STATE_PATH` to keep the
account across restarts) or `BROKER=alpaca` with paper keys
([EXECUTION.md](EXECUTION.md#connecting-an-alpaca-paper-account)). Then:

Compose starts the paper worker automatically (no `--profile trading` needed).
It probes `/health` on internal port 8081 and restarts on process exit.
The paper-only Docker command also runs a progress watchdog: a stalled loop
exits the process, allowing Docker's restart policy to restart it and perform
startup reconciliation. Docker alone does not restart unhealthy containers.
Optionally set `HEARTBEAT_URL` to a private HTTPS health-monitor ping URL; the
paper loop sends an empty request at most once a minute. Treat this URL as a
secret. No trading data is sent, and redirects are refused.
With `BROKER=none`, start only the analysis/dashboard services instead:
`docker compose --env-file .env -f docker/docker-compose.yml up -d api frontend`.
The fresh-install example uses `BROKER=simulated`; application Settings still
default to `none`. No market data is bundled.

Authenticated viewer API: `GET /api/v1/autopilot` (state/reason, next scheduled
job, last run per job, NYSE clock). Traders may `POST /api/v1/autopilot/pause`
or `/resume` with `{"reason": "your explanation"}`. These are paper-only,
entry-only controls; exits and protective stops continue and resume never
clears a halt or kill switch. Dashboard buttons arrive in a later PR.

Paper recovery also runs news ingestion each cycle and earnings/instrument
ingestion weekly. After daily bars, it checks the last 60 sessions for missing
bars and attempts up to two bounded repairs. Symbols with unresolved gaps are
excluded from entries, not exits. Unconfigured optional feeds are explicitly
reported as unavailable, not fabricated. Broker outages pause entries; only
a healthy clock and clean reconciliation release that automatic pause. A
manual pause remains in force. See [RISK_POLICY.md](RISK_POLICY.md#5-halts-and-the-kill-switch)
for the narrowly scoped paper daily-loss recovery rule.

```bash
trading trade account          # the broker account (read-only)
trading trade reconcile        # compare the journal with the broker; places nothing
trading worker run --once      # run what is due now
trading worker run --paper-only # the paper schedule (Docker starts this by default)
trading trade status | orders | trades | runs | report --generate
```

## Production, monitoring and backups

Production runs with the overlay `docker/docker-compose.prod.yml`: Caddy
terminates TLS and is the only published service; containers run with read-only
filesystems and no capabilities; Prometheus (rules in `docker/monitoring/`),
Alertmanager and a scheduled, encrypted backup service run alongside. Step by
step, with upgrades, restores and incident procedures: [RUNBOOKS.md](RUNBOOKS.md).

* `/metrics`: set `METRICS_TOKEN`; scrape with `Authorization: Bearer <token>`.
* Error reporting: set `SENTRY_DSN` (events are redacted and carry no user data).
* Backups by hand: `DATABASE_URL=... scripts/backup.sh /path/to/backups`
  (`BACKUP_PASSPHRASE_FILE` to encrypt); restore with `scripts/restore.sh ARCHIVE`.
* Load test (read-only): `python scripts/loadtest.py --url http://127.0.0.1:8000 --user viewer`.
* Login throttling: `LOGIN_ATTEMPTS_PER_IP` (20), `LOGIN_FAILURES_PER_USER` (5)
  per `LOGIN_WINDOW_SECONDS` (900); answers 429 with `Retry-After`. Behind a
  proxy, the client address comes from `X-Forwarded-For` only when the direct
  peer is trusted (`FORWARDED_ALLOW_IPS`); without a TLS proxy that overwrites
  the header, a client can choose its own address and evade the per-address
  limit (the per-username limit and the account lock still apply).
* API-wide quotas: `API_REQUESTS_PER_IP` (600) and `API_REQUESTS_PER_USER` (300)
  per `API_RATE_WINDOW_SECONDS` (60), including read-only requests. A request with
  a validly signed, unexpired token counts the first quota against its user, not
  its address, because browser traffic reaches the API through the dashboard's
  proxy and every operator can share one address; unsigned requests (sign-in)
  still count per address. Health,
  readiness and token-protected metrics are excluded. Redis counters are atomic
  and shared. On cache outage, logged, stricter **per-process aggregate** budgets
  replace shared counters (`X-RateLimit-Backend: degraded-local`); they are not
  shared across replicas. Emergency kill-switch activation has independent
  bounded quotas so normal traffic cannot exhaust its allowance. Worker
  leadership still fails closed; this fallback does not authorize trading.

## Users and roles

| Role | Can |
|---|---|
| `viewer` | read status, market data, runs, news |
| `trader` | viewer + start ingestion, signal-generation and backtest jobs, dry-run risk evaluations, turn the kill switch **on** (later: paper trading control) |
| `admin` | trader + users, audit log, unlock accounts, turn the kill switch **off**, reset a trading halt (later: live authorization, model promotion) |

The first admin is the default administrator ([First sign-in](#first-sign-in-the-default-administrator));
create further users through `POST /api/v1/users` or `trading create-user NAME --role ROLE`.
Passwords need 12+ characters from at least three character classes and are stored as
Argon2id hashes. Ten consecutive failed logins lock an account until an admin calls
`POST /api/v1/users/{username}/unlock`. Tokens expire after `ACCESS_TOKEN_MINUTES`.

## API overview

Interactive documentation: `/docs` (OpenAPI). Authenticate with
`POST /api/v1/auth/token` (form fields `username`, `password`) and send
`Authorization: Bearer <token>`.

The browser instead uses `POST /api/v1/auth/session`, same-origin secure cookies
and session-bound CSRF headers. `GET /api/v1/auth/session` restores only metadata.
Serve remote dashboard access over HTTPS; cookies never have an insecure mode.
Both login forms accept `otp` or `recovery_code` for an MFA-enabled user, but not
both. Migration 0020 invalidates existing tokens; sign in again after upgrading.

| Endpoint | Role | Purpose |
|---|---|---|
| `GET /health`, `GET /ready` | none | liveness / readiness (database, cache) |
| `GET /api/v1/system/status` | viewer | mode, live flag, config hash, market clock, providers, routing |
| `GET /api/v1/system/config` | viewer | active trading rules |
| `GET /api/v1/market/clock`, `/market/calendar` | viewer | NYSE clock and sessions/holidays |
| `GET /api/v1/instruments[/{symbol}]` | viewer | instruments |
| `GET /api/v1/market-data/bars/{symbol}` | viewer | stored bars; `as_of` for point-in-time reads |
| `GET /api/v1/market-data/quotes/{symbol}` | viewer | validated latest quote with feed type, age, staleness, issues |
| `GET /api/v1/data-quality/freshness/{symbol}`, `/gaps/{symbol}`, `/coverage` | viewer | data quality |
| `GET /api/v1/news`, `/earnings/{symbol}`, `/economic/{series}` | viewer | stored reference data |
| `POST /api/v1/ingestion/{bars,news,earnings,financials,economic}` | trader | start an ingestion job (202 + job id) |
| `GET /api/v1/jobs/{id}` | viewer | status and result of any background job (ingestion, signal generation, backtests); `/api/v1/ingestion/jobs/{id}` also works |
| `GET /api/v1/ingestion/runs`, `/runs/{id}` | viewer | ingestion run history with issues |
| `GET /api/v1/strategies` | viewer | configured strategies, versions, parameters, parameter hashes |
| `POST /api/v1/signals/generate` | trader | run strategies for a decision time (202 + job id, poll `/api/v1/jobs/{id}`); body `{"date": "YYYY-MM-DD"}` or `{"as_of": "...Z"}`, optional `symbols`, `strategies` |
| `GET /api/v1/signals`, `/signals/{id}` | viewer | stored signals; filters `symbol`, `strategy`, `action`, `actionable_only`, `run_id`, `since`, `until` |
| `GET /api/v1/signals/runs`, `/signals/runs/{id}` | viewer | signal-generation runs with config hash, parameters, counts, errors |
| `GET /api/v1/indicators/{symbol}` | viewer | latest standard indicator values from bars available at `as_of` |
| `POST /api/v1/backtests`, `/backtests/walk-forward`, `/backtests/compare` | trader | queue a backtest, walk-forward evaluation or comparison (202 + job id; `run_id` is the backtest id) |
| `GET /api/v1/backtests`, `/backtests/{id}`, `/backtests/{id}/trades`, `/backtests/{id}/equity` | viewer | stored results; every response includes the data range, provenance, costs and assumptions |
| `GET /api/v1/risk/status` | viewer | kill switch, halt, limits in force, latest account equity |
| `POST /api/v1/risk/kill-switch/activate` | trader | block every order (`{"reason": ...}`) |
| `POST /api/v1/risk/kill-switch/deactivate`, `/risk/halt/reset` | admin | allow trading again (`{"reason": ..., "confirm": true}`) |
| `POST /api/v1/risk/evaluate` | trader | dry-run risk decision with every check, stored; places nothing |
| `GET /api/v1/risk/decisions`, `/risk/decisions/{id}` | viewer | stored risk decisions |
| `POST /api/v1/auth/password` | any signed-in user | change your own password (`current_password`, `new_password`); returns a new token and revokes the others |
| `GET/POST /api/v1/users`, `POST /users/{u}/unlock` | admin | user management |
| `GET /api/v1/audit` | admin | audit log |

## Ingesting data

```bash
trading ingest instruments                       # metadata for the universe (Polygon)
trading ingest bars                              # whole universe, incremental, from data.history_start
trading ingest bars --symbols AAPL --mode refresh --start 2015-01-01   # overwrite history
trading ingest news 2024-01-01
trading ingest earnings 2024-01-01 2025-12-31
trading ingest financials
trading ingest economic
trading coverage
trading gaps AAPL 2024-01-01 2024-12-31
```

Modes: `incremental` (default; continues from the last stored bar and re-checks it),
`full` (re-fetches the range, keeps stored rows), `refresh` (re-fetches and
overwrites). Incremental runs detect when an adjusted history was re-based by a
split or dividend and refresh that symbol automatically. Scheduling (daily after the
close) arrives with the worker in Phase 6; until then use cron or the API.

## Generating signals

Signals are proposals only; nothing is traded (see [STRATEGIES.md](STRATEGIES.md)).

```bash
trading strategies                               # enabled strategies, versions, parameter hashes
trading signals generate --date 2024-07-10       # decide at that session's close
trading signals generate                         # decide now (after the close: today's bar)
trading signals generate --symbols AAPL,MSFT --strategies momentum,breakout
trading signals list --actionable-only
trading signals list --symbol AAPL --strategy momentum
trading signals runs
trading indicators AAPL --as-of 2024-07-10T20:00:00Z
```

Each run is stored with the decision time, the trading-config hash and every
strategy's version and parameters; re-running a decision time keeps the first
stored signals. Scheduling (after each close) arrives with the worker in Phase 6.

## Running backtests

Backtests use only stored bars, so ingest history first (it needs at least
`lookback_bars` sessions before the start date for full warm-up). Nothing is
traded and the trading config is never changed. Details, formulas and
limitations: [BACKTESTING.md](BACKTESTING.md).

```bash
trading backtest run momentum --start 2021-01-04 --end 2024-06-28
trading backtest run breakout --start 2021-01-04 --end 2024-06-28 --param channel=55
trading backtest walk-forward breakout --start 2016-01-04 --end 2024-06-28 --grid channel=20,55
trading backtest compare --start 2021-01-04 --end 2024-06-28
trading backtest list
trading backtest show 3 --trades 20
```

Every result shows the data range, the providers and a fingerprint of the bars
used, the cost model and the assumptions. A result computed on synthetic data
says so first. Walk-forward verdicts are `rejected` or `not_rejected`;
`not_rejected` is not a recommendation to trade.

## Risk controls

Every order is decided by the risk engine; limits live only in the `risk:`
section of `config/trading.yaml` and change only by editing it and restarting.
Details: [RISK_ENGINE.md](RISK_ENGINE.md).

```bash
trading risk status                                  # kill switch, halt, limits, latest equity
trading risk kill-switch on --reason "broker outage" # blocks every order, exits included
trading risk kill-switch off --reason "reconciled"   # asks you to type RESUME TRADING
trading risk reset-halt --reason "reviewed the loss" # clears a daily-loss/drawdown halt
trading risk evaluate AAPL --equity 100000 --cash 100000 --stop 180   # dry run, stored
trading risk decisions --rejected
trading risk decision 12
```

A dry run uses the portfolio you describe, the real kill switch and halt, and
the latest stored daily bars; it never places an order and never sets or clears
a halt. Halts trip automatically from account snapshots, which the Phase 6
broker integration records; until then use the kill switch to stop trading.

## Prediction models, sentiment and filings

Research outputs only; details, the validation gate and limitations are in
[ML.md](ML.md). Two settings in `.env`:

* `MODEL_SIGNING_KEY` (>= 32 characters, required in production) signs stored
  models; a model whose signature does not verify is never loaded. Keep it
  stable and secret: changing it makes every stored model unloadable (retrain),
  and anyone holding it plus database write access could plant a model.
* `SEC_EDGAR_USER_AGENT` enables SEC EDGAR filings. The SEC requires a name and
  a contact e-mail address, e.g. `Example Corp ops@example.com`; no account or
  key is needed.

```bash
trading ingest bars --start 2015-01-02                     # real bars first
trading ai train direction logistic --start 2016-01-04 --end 2024-06-28 --horizon 5
trading ai model 1                                         # evaluation and validation checks
trading ai approve 1 --reason "reviewed"                   # admin; type APPROVE 1
trading ai compare 1                                       # vs the production model or baseline
trading ai promote 1 --reason "beats champion"             # admin; type PROMOTE 1
trading ai predict AAPL --name direction-5d
trading ai rollback direction-5d --reason "..."            # admin; type ROLLBACK direction-5d

trading ingest news --start 2024-06-01 && trading ai sentiment score
trading ingest filings --symbols AAPL,MSFT && trading ai filings score
trading ai events detect && trading ai sentiment show AAPL
```

Training and comparisons use every CPU core (gradient boosting and BLAS) and run
one at a time per process. If more than one process may train at once (the API
and a CLI command, several API replicas), give each a share of the cores with
`OMP_NUM_THREADS` (e.g. `2` for two processes on 4 cores): oversubscribed
gradient boosting slowed down more than 20-fold in testing.

Most model specifications should be expected to fail validation on real daily
data; a failed candidate stays in the registry and cannot be approved. Nothing
is promoted, retrained or used automatically, and no model output can change a
risk limit.

## Tests

```bash
pytest                                   # SQLite, no services needed
TEST_DATABASE_URL=postgresql+psycopg://trading:trading@localhost:5432/trading_test \
TEST_REDIS_URL=redis://localhost:6379/15 pytest     # PostgreSQL + Redis, as in CI
ruff check . && ruff format --check .
alembic -x url=$TEST_DATABASE_URL check  # models and migrations agree
```

Test fixtures use synthetic, clearly labelled random-walk prices to exercise code
paths. They are not market data and are never written outside test databases.

## Troubleshooting

| Symptom | Cause / fix |
|---|---|
| 403 `password_change_required` | the account signed in with the default password; change it first ([First sign-in](#first-sign-in-the-default-administrator)) |
| `provider 'x' is routed for bars but is not configured` | the key for that provider is missing; add it or change `data.routing` |
| `JWT_SECRET of at least 32 characters is required in production` | set `JWT_SECRET` |
| `TRADING_MODE=live requires ...` | intended: see the live-trading gate above |
| ingestion job `rejected: lock ... is held` | the same ingestion is already running (another worker or request) |
| quote `usable: false` / `is_stale: true` | read `issues`: crossed or stale quote, delayed feed outside the session, etc. |
| `circuit open after repeated failures` | the provider failed repeatedly; calls resume automatically after 60 s |
| backtest `no stored bars for any requested symbol` | ingest bars for the symbols and range first |
| backtest `end ... is after the last completed session` | backtests use completed sessions only; pick an earlier end date |
| walk-forward `needs at least N sessions` | widen the range or pass smaller `--train` / `--test` |
| warning `fewer than the N bars the strategy needs at the start` | ingest more history before the start date; early decisions were HOLD |
| `MODEL_SIGNING_KEY of at least 32 characters is required in production` | set `MODEL_SIGNING_KEY` (keep it stable) |
| warning `MODEL_SIGNING_KEY is not set` (development) | models trained by this process cannot be loaded after it exits; set the key |
| `model artifact signature does not verify` | the model was signed with another key (or tampered); retrain it with the current key |
| `model was trained with scikit-learn X` | the installed version changed; retrain the model |
| training `walk-forward validation needs at least N sessions` | widen the range or lower `ai.walk_forward` sizes |
| approve `failed validation` | intended: the model did not pass every check (`trading ai model ID` lists them) |
| promote `no comparison against champion N` | run `trading ai compare ID` first (comparisons older than the champion's promotion do not count) |
| `SEC EDGAR requires SEC_EDGAR_USER_AGENT` | set `SEC_EDGAR_USER_AGENT` to a name and contact e-mail |
| training or a comparison seems to hang, every core busy | another process is training at the same time; set `OMP_NUM_THREADS` per process so their sum is at most the number of cores |
| `no production model for direction-5d` | none promoted yet, or it was retired; predictions never fall back to candidates |
