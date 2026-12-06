# Setup and Operations

## Requirements

* Python 3.12+ (developed and tested on 3.13)
* PostgreSQL 14+ (tested on 16) — SQLite works for tests and quick local trials
* Redis 6+ (tested on 7) — optional for a single process; required for multiple
  API replicas or workers (shared cache, locks, job status)
* Docker 24+ with Compose v2.24+ for the containerized stack

## Option A: Docker Compose (recommended)

```bash
cp .env.example .env
# Edit .env: set POSTGRES_PASSWORD, JWT_SECRET (>= 32 chars) and any provider keys.
python -c "import secrets; print(secrets.token_urlsafe(48))"   # a JWT_SECRET

docker compose --env-file .env -f docker/docker-compose.yml up -d --build
docker compose --env-file .env -f docker/docker-compose.yml run --rm api create-user admin --role admin
curl http://127.0.0.1:8000/ready
```

The stack runs PostgreSQL, Redis, a one-shot `migrate` service and the API (bound to
`127.0.0.1:8000`; put a TLS reverse proxy in front for remote access). The image runs
as a non-root user with `ENVIRONMENT=production`, which refuses to start without
`JWT_SECRET`. Any CLI command can be run in the container:

```bash
docker compose --env-file .env -f docker/docker-compose.yml run --rm api ingest bars --symbols SPY,AAPL
```

`ATS_ENV_FILE=/abs/path` selects a different env file for the containers.
Behind a TLS-intercepting proxy, build with
`docker build --secret id=pip_ca,src=/path/to/ca.crt -f docker/Dockerfile .`.

## Option B: local development

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"

# PostgreSQL: create a role and database (example)
sudo -u postgres psql -c "CREATE USER trading WITH PASSWORD 'trading';"
sudo -u postgres createdb -O trading trading

cp .env.example .env              # adjust DATABASE_URL / REDIS_URL, add provider keys
trading init-db                   # apply migrations
trading create-user admin --role admin
trading config-check
trading serve                     # http://127.0.0.1:8000/docs
```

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

From Phase 6, live trading additionally requires an admin authorization recorded in
the audit log, a paper-trading record meeting `paper_trading.min_trading_days` and
`min_closed_trades`, and separate live broker credentials. The system never switches
from paper to live on its own.

## Users and roles

| Role | Can |
|---|---|
| `viewer` | read status, market data, runs, news |
| `trader` | viewer + start ingestion, signal-generation and backtest jobs, dry-run risk evaluations, turn the kill switch **on** (later: paper trading control) |
| `admin` | trader + users, audit log, unlock accounts, turn the kill switch **off**, reset a trading halt (later: live authorization, model promotion) |

Create the first admin with the CLI; further users through `POST /api/v1/users`.
Passwords need 12+ characters from at least three character classes and are stored as
Argon2id hashes. Ten consecutive failed logins lock an account until an admin calls
`POST /api/v1/users/{username}/unlock`. Tokens expire after `ACCESS_TOKEN_MINUTES`.

## API overview

Interactive documentation: `/docs` (OpenAPI). Authenticate with
`POST /api/v1/auth/token` (form fields `username`, `password`) and send
`Authorization: Bearer <token>`.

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
