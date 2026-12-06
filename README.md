# AI Trading System

An AI-assisted stock trading platform built for capital preservation first: market
data ingestion with validation and point-in-time storage, quantitative and ML
analysis, strategy signals, an independent risk engine, backtesting, paper trading,
and (explicitly gated, disabled by default) live execution.

> **No promise of profit.** No strategy in this system is assumed to work. Model
> outputs are probabilistic inputs that can be wrong; every order must pass a
> deterministic risk engine that AI code cannot override. Paper trading is the
> default and the system never promotes itself to live trading.
> This software is not investment, legal or tax advice.

## Status

| Phase | Scope | Status |
|---|---|---|
| 1 | Core infrastructure, database, configuration, market data | **done** — see [Phase 1 report](docs/ROADMAP.md#phase-1-report) |
| 2 | Technical indicators and strategies | **done** — see [Phase 2 report](docs/ROADMAP.md#phase-2-report) |
| 3 | Backtesting and performance analytics | **done** — see [Phase 3 report](docs/ROADMAP.md#phase-3-report) |
| 4 | Risk management and position sizing | **done** — see [Phase 4 report](docs/ROADMAP.md#phase-4-report) |
| 5 | AI prediction and sentiment | **done** — see [Phase 5 report](docs/ROADMAP.md#phase-5-report) |
| 6 | Paper trading and brokerage integration | **done** — see [Phase 6 report](docs/ROADMAP.md#phase-6-report) |
| 7 | Dashboard and notifications | **done** — see [Phase 7 report](docs/ROADMAP.md#phase-7-report) |
| 8 | Optimization, security hardening, monitoring, deployment | **done** — see [Phase 8 report](docs/ROADMAP.md#phase-8-report) |

No market data is bundled. Connect providers with your own API keys
([docs/DATA_PROVIDERS.md](docs/DATA_PROVIDERS.md)) or load your own CSV files.

## Quick start

```bash
cp .env.example .env    # set POSTGRES_PASSWORD, JWT_SECRET, MODEL_SIGNING_KEY, provider keys
docker compose --env-file .env -f docker/docker-compose.yml up -d --build
docker compose --env-file .env -f docker/docker-compose.yml run --rm api create-user admin --role admin
open http://127.0.0.1:3000          # dashboard (API docs: http://127.0.0.1:8000/docs)
```

Local development, configuration, the live-trading gate, API overview and operations:
[docs/SETUP.md](docs/SETUP.md).

## Documentation

* [Architecture](docs/ARCHITECTURE.md) — principles, components, data flows, security model
* [Roadmap](docs/ROADMAP.md) — phases, acceptance criteria, status and phase reports
* [Risk engine](docs/RISK_ENGINE.md) — every check, sizing, kill switch, halts, approvals
* [Risk register](docs/RISKS.md) — financial and technical risks and mitigations
* [Data providers](docs/DATA_PROVIDERS.md) — API keys, capabilities, point-in-time rules
* [Indicators and strategies](docs/STRATEGIES.md) — signal rules, conventions, what confidence means
* [Backtesting](docs/BACKTESTING.md) — fills, costs, metrics, walk-forward, provenance, limitations
* [Prediction models and sentiment](docs/ML.md) — features, labels, purged validation, calibration, registry, sentiment, events, limitations
* [Dashboard and notifications](docs/DASHBOARD.md) — pages, controls, e-mail setup, routing
* [Setup and operations](docs/SETUP.md)
* [Runbooks](docs/RUNBOOKS.md) — production deployment, upgrades, backups and restore, incidents

## Repository layout

```
backend/
  core/        config + live gate, NYSE calendar, clock, logging/redaction, cache/locks,
               rate limiting, circuit breaker, security, background jobs
  database/    SQLAlchemy models, repositories, Alembic migrations
  data/        providers (Alpaca, Polygon, Finnhub, Alpha Vantage, SEC EDGAR, CSV), validation,
               data quality, ingestion, read service
  strategies/  indicators, point-in-time context, signal model, 7 strategies, signal service
  backtesting/ engine, cost model, metrics, benchmarks, walk-forward, provenance, service
  risk/        pure risk engine, sealed approvals, kill switch, halts, risk service
  ai/          features, labels, purged walk-forward training, calibration, model registry,
               predictions, lexicon sentiment, event detection
  execution/   order gateway (the only caller of a broker); brokerages/: broker interface
  notifications/ event routing, de-duplication, e-mail channel
  api/         FastAPI app and routers
  cli.py       `trading` operator CLI
config/        trading.yaml (rules; no secrets)
docker/        Dockerfiles, docker-compose.yml (+ .prod.yml: TLS, hardening, monitoring, backups)
scripts/       backup.sh, restore.sh, loadtest.py
frontend/      Next.js + TypeScript dashboard
docs/          architecture, roadmap, risks, providers, strategies, backtesting, risk engine, ML, setup
tests/         unit, integration, api
```
