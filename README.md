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

Second development cycle (new specification; numbering continues from the
specification, not the table above). Honest status in
[DEVELOPMENT_STATUS.md](docs/DEVELOPMENT_STATUS.md):

| Phase | Scope | Status |
|---|---|---|
| 8 | XGBoost, 2/5/10-session models, calibration, market regime engine | implemented and tested; never trained on real data |
| 9 | Scanner and ranking, pullback strategy, shared exit policy | implemented and tested |
| 10 | Spec risk limits, portfolio and sector risk, emergency procedure | implemented and tested |
| 11 | Paper-validation program, prediction monitoring and drift | implemented and tested; **0 paper trades so far** |
| 12 | MFA, token revocation, credential vault, least-privilege DB role | implemented and tested; open findings in [SECURITY_REVIEW.md](docs/SECURITY_REVIEW.md) |
| 13 | Azure deployment plan (Container Apps), staging/production templates | plan and validated templates; **not deployed** |
| 14 | Organizations, broker connections, per-org risk, RLS | foundation only; see [SAAS_READINESS.md](docs/SAAS_READINESS.md) |
| 15 | Readiness assessment, runbook, weekly/monthly reports | done |

**Not production-ready for live trading.** There is no paper-trading track
record, and nothing in this repository is evidence of profitability.

No market data is bundled. Connect providers in the setup wizard with your own API keys
([docs/DATA_PROVIDERS.md](docs/DATA_PROVIDERS.md)) or load your own CSV files.

## Quick start

```bash
python3 scripts/init_env.py   # creates .env with generated host secrets, including the vault key
docker compose --env-file .env -f docker/docker-compose.yml up -d --build
open http://127.0.0.1:3000          # dashboard (API docs: http://127.0.0.1:8000/docs)
```

On Windows, [use Docker Engine and Compose in WSL](docs/SETUP.md#windows-without-docker-desktop)
without installing Docker Desktop.

New here? [How it works](docs/HOW_IT_WORKS.md) explains the site flow, the
worker's day and where AI is (and is not) used. In short, picks and orders are
rule-based, and model forecasts are advisory only. The one exception is the
opt-in, paper-only `claude_trader` strategy, which is disabled by default. When
enabled, Claude proposes trades but the risk engine still sizes and approves them.

Sign in as `admin` / `ChangeMe-Admin-1!`. The resumable **/setup** wizard walks
through a new password, optional MFA with recovery codes, an Alpaca **paper**
connection, optional providers and e-mail/webhooks, a risk profile and reviewed strategy
choices. Press **Start autopilot** after reviewing the account and limits.
Broker/provider/SMTP/webhook secrets are encrypted in the existing vault, not written to
YAML. API and worker must share the same persistent vault key; see
[first sign-in](docs/SETUP.md#first-sign-in-the-default-administrator) and the
[dashboard user guide](docs/USER_GUIDE.md).

The **paper worker starts by default**, with a private liveness probe and
`restart: unless-stopped`; no Compose profile is needed. The example environment
uses the simulated broker. Choose and verify Alpaca paper keys in the wizard;
the worker adopts saved connections without a restart. Missing keys leave it
healthy and waiting, never silently using simulation. If the latest session's price
history is missing when it starts (a new install, or setup finished on a weekend or
before the open), it downloads it and runs the scan right away, so the next
session can trade on paper. Home shows a first-session checklist until then. Incomplete setup blocks
entries, not protective exits. Stored, fresh market data is still required;
starting the worker is not evidence of profitability.
After each session, **Reports** explains its trades, risk decisions, benchmark
gaps and provisional next watchlist. Deliver daily/weekly/monthly digests by
e-mail or Slack/Discord/ntfy/Pushover/generic webhook, with reviewed per-event
channel routing in **Settings**. Test each destination in **Connections**.
The authenticated `/api/v1/autopilot` API reports its schedule and supports
trader pause/resume without changing risk halts or the kill switch.
Browser sign-in uses Secure httpOnly cookies and session-bound CSRF checks,
not browser-stored tokens. Use HTTPS for remote access (plain-HTTP LAN
addresses cannot carry these cookies). MFA supports one-use recovery codes;
API-wide quotas and dependency-audit CI are described in the
[security review](docs/SECURITY_REVIEW.md). Upgrading through migration 0020
requires signing in again.
Paper recovery repairs bounded data gaps, skips affected symbols, suspends
entries during broker outages, and requires clean reconciliation to recover.
The paper worker watchdog exits a stalled process so Docker can restart it;
optional `HEARTBEAT_URL` pings can detect a dead host. Guarded next-session
daily-loss recovery never resets drawdown or the kill switch.
Paper strategy evidence now includes modeled after-cost performance and an
opt-in, disable-only auto-bench rule. None of the default strategies passed
walk-forward; paper trading gathers evidence, not a promise of profit.
Each paper session now freezes its watchlist from the static universe and
eligible prior-session scanner candidates (default `both`, up to 20 scanner
symbols). Missing or stale scans trigger an audited, notified static fallback.
Every entry remains independently risk-approved; exits are not restricted by
the new watchlist.
Open **Settings** to choose a risk profile, tighten limits, enable or disable
strategies, narrow trading hours and review notification filters. Review the
diff and provide a reason before saving; the worker reloads at its next tick,
without YAML edits or a restart. Version history supports reviewed rollback.
Optional weekly model research and automatic paper promotion are **off by
default**. Enable them separately in Settings; AI analysis shows challenger
evidence and human registry controls, including one-click rollback. Automatic
promotion requires a real-data established champion, improved out-of-sample
calibration/Brier and no drift; models never gain order or risk-control authority.
Administrators can also reset a paper run with typed confirmation: cancel
working orders, risk-check position closes, retain the archived evidence, then
start a separate validation clock. Cash is not replenished and trading stays
paused until explicitly resumed. The kill switch cannot be bypassed.
The **Autopilot** home page shows paper state and reasoned pause/resume,
the next job and today's job history, stop-based open risk, current-run
equity against SPY and plain-language fills and operational alerts.
Authenticated live updates refresh the dashboard; automatic polling takes
over if the stream is unavailable.
**Positions** shows recorded broker protection and stored daily mini charts.
The **Journal** explains each trade's scanner/signal/risk/order/exit chain and
exports a filtered page; archives require explicit selection. **More pages**
opens regime, paper validation, system health, reports, glossary and help.
Administrators can manage users and encrypted connections in the browser.
Strategies now pairs after-cost paper evidence with reviewed enable/disable and
human bench resume. Theme selection supports light, dark or device defaults.
For engineering acceptance without waiting for market sessions, the isolated
`trading replay --start YYYY-MM-DD --end YYYY-MM-DD` command drives the real
worker against stored history and a simulated account. See
[replay evidence and limitations](docs/REPLAY.md); it never counts as real paper
validation.

For a persistent paper host, follow the [NUC deployment guide](docs/DEPLOYMENT_NUC.md).
The production stack runs encrypted backups at startup and nightly at 07:00 UTC,
checks each by restoring into an owned scratch database, and exposes backup health.
Independent Prometheus rules cover exact-leader stalls, repeated job failures and
broker outages; import the private Grafana dashboard in `docker/monitoring`.
Host provisioning, off-site recovery and external notification delivery still require
operator acceptance; local replay is not a real paper-trading track record.

Local development, configuration, the live-trading gate, API overview and operations:
[docs/SETUP.md](docs/SETUP.md).

## Documentation

* [How it works](docs/HOW_IT_WORKS.md) — start here: site flow, setup wizard, key storage, the worker's day, where AI is used
* [Architecture](docs/ARCHITECTURE.md) — principles, components, data flows, security model
* [Roadmap](docs/ROADMAP.md) — phases, acceptance criteria, status and phase reports
* [Risk engine](docs/RISK_ENGINE.md) — every check, sizing, kill switch, halts, approvals
* [Risk register](docs/RISKS.md) — financial and technical risks and mitigations
* [Data providers](docs/DATA_PROVIDERS.md) — API keys, capabilities, point-in-time rules
* [Indicators and strategies](docs/STRATEGIES.md) — signal rules, conventions, what confidence means
* [Backtesting](docs/BACKTESTING.md) — fills, costs, metrics, walk-forward, provenance, limitations
* [Prediction models and sentiment](docs/ML.md) — features, labels, purged validation, calibration, registry, sentiment, events, limitations
* [Dashboard user guide](docs/USER_GUIDE.md) — using the system from the web dashboard, page by page
* [Dashboard and notifications](docs/DASHBOARD.md) — pages, controls, e-mail setup, routing
* [Setup and operations](docs/SETUP.md)
* [Runbook](docs/RUNBOOK.md) — index; emergency, drift, MFA loss, key rotation, credential compromise
* [Runbooks](docs/RUNBOOKS.md) — production deployment, upgrades, backups and restore, incidents
* [Development status](docs/DEVELOPMENT_STATUS.md) — readiness assessment and test evidence
* [Gap analysis](docs/DEVELOPMENT_GAP_ANALYSIS.md) — audit at the start of the second cycle
* [Risk policy](docs/RISK_POLICY.md) — limits, regime, exits, halts, emergency procedure
* [Paper-trading validation](docs/PAPER_TRADING_VALIDATION.md) — criteria, result categories, procedure
* [Security review](docs/SECURITY_REVIEW.md) — controls, findings, secret inventory
* [Home server (Intel NUC) deployment](docs/DEPLOYMENT_NUC.md) — start-to-finish setup on one machine, private access over Tailscale, `scripts/deploy-nuc.sh` for updates
* [Azure deployment](docs/DEPLOYMENT_AZURE.md) — plan and Container Apps templates (not deployed)
* [SaaS readiness](docs/SAAS_READINESS.md) — tenancy status, operational and regulatory requirements

## Repository layout

```
backend/
  core/        config + live gate, NYSE calendar, clock, logging/redaction, cache/locks,
               rate limiting, circuit breaker, security, background jobs
  database/    SQLAlchemy models, repositories, Alembic migrations
  data/        providers (Alpaca, Polygon, Finnhub, Alpha Vantage, SEC EDGAR, CSV), validation,
               data quality, ingestion, read service
  strategies/  indicators, point-in-time context, signal model, 8 strategies, exit policy,
               signal service
  backtesting/ engine, cost model, metrics, benchmarks, walk-forward, provenance, service
  risk/        pure risk engine, sealed approvals, kill switch, halts, risk service
  ai/          features, labels, purged walk-forward training, calibration, model registry,
               predictions, lexicon sentiment, event detection
  regime/      market regime engine
  scanner/     eligibility screen and ranking scanner
  tenancy/     organizations, memberships, encrypted broker connections, RLS
  execution/   order gateway (the only caller of a broker); trading loop, emergency procedure,
               reports, paper validation; brokerages/: broker interface
  notifications/ event routing, de-duplication, e-mail channel
  api/         FastAPI app and routers
  cli.py       `trading` operator CLI
config/        trading.yaml (rules; no secrets)
docker/        Dockerfiles, docker-compose.yml (+ .prod.yml: TLS, hardening, monitoring, backups)
scripts/       init_env.py (first-run secrets), backup.sh, restore.sh, loadtest.py
frontend/      Next.js + TypeScript dashboard
docs/          architecture, roadmap, risks, providers, strategies, backtesting, risk engine, ML, setup
tests/         unit, integration, api
```

## Daily US market scanner

The analysis-only `/scanner` dashboard publishes up to 20 objectively ranked
setups with technicals, strategy explanations, reference-account sizing, events,
forecast availability and historical audits. Manual and scheduled runs share
completed-session validation and duplicate protection. Scanning never places orders.
The separate paper execution worker may use those candidates in the next
session's frozen watchlist, but only from a prior-session scan completed before
the next open. Intraday scans cannot alter that session's selection. Entry and
protective orders retain the watchlist/candidate IDs for explanation and audit.

Provider-wide discovery must be configured; the default stored universe is
explicitly reported as partial market coverage. Real-market/provider acceptance
remains unverified, not evidence of profitability or readiness for live trading.
See [setup and implementation](docs/DAILY_SCANNER.md),
[objective scoring](docs/SCANNER_SCORING.md), and
[validation evidence and limitations](docs/SCANNER_VALIDATION.md).
