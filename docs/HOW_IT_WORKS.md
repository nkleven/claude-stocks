# How it works: from first sign-in to the first paper trade

A plain-language map of the site, the setup wizard, what the background worker
does each day, and where AI is (and is not) used. For page-by-page detail see the
[dashboard user guide](USER_GUIDE.md); for installation options see
[SETUP.md](SETUP.md).

> Paper trading only. Nothing here is a promise of profit, and no strategy in this
> repository passed walk-forward validation. Every order must pass the risk engine.

## Contents

1. [The short version](#1-the-short-version)
2. [Before the first sign-in (host owner)](#2-before-the-first-sign-in-host-owner)
3. [The setup wizard, step by step](#3-the-setup-wizard-step-by-step)
4. [How your keys are stored](#4-how-your-keys-are-stored)
5. [What happens after you press Start](#5-what-happens-after-you-press-start)
6. [How a stock gets picked and traded](#6-how-a-stock-gets-picked-and-traded)
7. [Where AI is used, and where it is not](#7-where-ai-is-used-and-where-it-is-not)
8. [Site map: which page answers which question](#8-site-map-which-page-answers-which-question)
9. [Beta-testing checklist](#9-beta-testing-checklist)

---

## 1. The short version

```
 host owner                         administrator (browser)                    background worker
 ──────────                         ───────────────────────                    ─────────────────
 python3 scripts/init_env.py   ──►  sign in as admin                      ──►  waits for a paper connection
 docker compose up                  /setup wizard (8 steps)                    picks up saved keys, no restart
                                    Start autopilot                       ──►  catch-up: missing price history + scan
                                    Home: first-session checklist              09:45-15:45 ET: trading cycles
                                    daily glance: Home, Positions, Journal     17:00 / 17:30 ET: data, scan, report
```

There are three processes: the **API**, the **dashboard** (what you see) and
the **worker**. The worker does all the scheduled work: data, scanning, trading and
reports. The dashboard never places an order itself. It records your settings
and requests, and shows what the worker did.

## 2. Before the first sign-in (host owner)

```bash
python3 scripts/init_env.py      # creates .env and generates the host secrets
docker compose --env-file .env -f docker/docker-compose.yml up -d --build
open http://127.0.0.1:3000
```

`scripts/init_env.py` copies `.env.example` to `.env` and fills each *empty* host
secret with a random value. These are `POSTGRES_PASSWORD`, `APP_DATABASE_PASSWORD`,
`JWT_SECRET`, `MODEL_SIGNING_KEY` and **`CREDENTIAL_ENCRYPTION_KEYS`**, the vault
key that encrypts every API key you enter later. It never overwrites a value that is
already set, prints only names (never values), and makes `.env` readable only by
its owner. **Back up `CREDENTIAL_ENCRYPTION_KEYS`**: without it, saved keys and MFA
enrolments cannot be decrypted.

You do **not** put Alpaca or data-provider keys in `.env` for the normal flow. The
wizard collects them. If the vault key is missing, the wizard shows a red banner
and refuses to accept keys rather than store them insecurely.

## 3. The setup wizard, step by step

Sign in as `admin` / `ChangeMe-Admin-1!`. Administrators are sent to **/setup**
until it is finished. Progress is saved on the server, so you can leave and resume.
A collapsible **How setup and paper trading work** panel at the top summarizes
this page.

| # | Step | Required? | What you need | What it does |
|---|---|---|---|---|
| 1 | Your password | yes | nothing | replaces the default password; signs out other sessions |
| 2 | Account security | optional (unless `REQUIRE_ADMIN_MFA=true`) | a passkey or an authenticator app | passkey (WebAuthn) and/or TOTP two-factor sign-in, plus one-use recovery codes |
| 3 | Paper account | **yes** | **Alpaca paper key ID + secret** ([paper dashboard](https://app.alpaca.markets/paper/dashboard/overview) → API keys) | validates the keys against Alpaca's fixed *paper* endpoint, checks the account is flat, records the starting balance, opens a paper run |
| 4 | Market data | yes (price history) | nothing extra: Alpaca paper keys include the free IEX price feed. Optional: [Finnhub](https://finnhub.io/register) (earnings, news), [Polygon](https://polygon.io/dashboard/signup) (company info), [Alpha Vantage](https://www.alphavantage.co/support/#api-key) (economic data) | stores optional provider keys encrypted; confirms a price-history source exists |
| 5 | Notifications | optional (skip explicitly) | SMTP settings, or a Slack/Discord/ntfy/Pushover/generic webhook URL | daily/weekly/monthly digests and operational alerts; **Send test** before continuing |
| 6 | Risk profile | yes | a choice | applies a reviewed risk profile (Conservative is the default suggestion) within the host's hard ceilings |
| 7 | Strategies | yes (at least one) | a choice | enables strategies; shows each one's published historical evidence |
| 8 | Review and start | yes | nothing | reconciles the paper account once more, then requests **running** |

Market data shows price history, earnings, and company information separately.
Keys entered here are tested online against the relevant data endpoint before
being saved. Green means the routed provider passed that test with its current
saved keys. Previously saved or externally configured keys are not marked green
until tested here. A successful test does not guarantee future access or access
to every endpoint in the subscription.

Every change shows a before/after diff and is recorded in the audit log with
a reason. Alpaca *live* keys are never collected by the wizard. Live trading has
a separate, deliberately difficult gate (see [SETUP.md](SETUP.md)).

## 4. How your keys are stored

* Keys travel once, over the browser's authenticated session (Secure httpOnly
  cookie plus CSRF check), to the API.
* The API encrypts them with **Fernet** (AES-128-CBC plus HMAC-SHA256) using
  `CREDENTIAL_ENCRYPTION_KEYS`, and binds each ciphertext to its purpose. A value
  copied into another row does not decrypt there. Code: `backend/core/vault.py`,
  `backend/core/credentials.py`.
* Only the ciphertext and a version number are stored in the database
  (`platform_secrets`). No API response ever returns a key, and the dashboard
  never puts one in browser storage.
* The worker decrypts keys in memory when it builds its broker and data clients.
  It reloads them at its next tick after a change, so no restart is needed.
* Replace or remove keys later in **More pages → Connections** (administrators
  only). Key rotation and compromise procedures: [RUNBOOK.md](RUNBOOK.md).
* Legacy environment-variable keys (`ALPACA_PAPER_API_KEY_ID`, ...) still work,
  but they are plain text in `.env`. Prefer the wizard.

## 5. What happens after you press Start

**Start autopilot** reconciles the Alpaca paper account (it must be active, flat
and funded), marks setup complete and sets the autopilot to *running*. It does not
buy anything immediately. From then on the **worker** runs on a schedule (New
York time, NYSE calendar, early closes respected):

| When | Job | What it does |
|---|---|---|
| worker start, then every few minutes around the session | reconciliation | compares the broker account with local records: fills, positions, equity; applies automatic halts |
| **within a minute of Start, if needed** | **catch-up** | if the latest completed session's daily bars are missing (new install, weekend or holiday setup, setup before the open, or the host was down at 17:00), downloads them now. Before the next open it also runs that session's market analysis, so the next session has fresh data and a scan |
| before the open | watchlist freeze | the session's symbols are fixed: configured universe plus up to 20 scanner picks from the prior session's scan; if no scan exists, the configured universe only (audited, notified) |
| 09:45-15:45, every 15 min | trading cycle | reconcile → strategies generate signals for the watchlist and open positions → risk engine approves or rejects each → approved entries sent to Alpaca paper with protective stops → reconcile |
| each cycle (if a news provider is connected) | news | stores recent articles |
| first session of each week, 09:00 | earnings, instruments | refreshes earnings dates and company information (needs Finnhub / Polygon) |
| 17:00 | ingestion | daily bars for the universe, watchlist and held symbols, plus bounded gap repair |
| after ingestion | market analysis | records the market regime, runs the scanner for tomorrow, monitors recorded model predictions |
| 17:30 | daily report | session report; weekly/monthly summaries after the last session of the period |
| weekly (opt-in, off by default) | model maintenance | trains challenger prediction models on stored history |

**Paper trading the next session.** With the catch-up, finishing setup at any
time before a session opens is enough for that session to trade. That covers a
weekday evening, a weekend or early morning, provided price history downloads
successfully. Finishing *during* a session also works: the catch-up runs right
away, and later cycles that day use the fresh data. Until the first trading cycle
completes, **Home** shows a *Getting ready for the first paper session* checklist:
autopilot state, account check, price history, daily scan and the next open.

A session with no trades is normal. An entry needs a strategy signal on fresh
data that also passes every risk-engine limit: position size, open risk,
portfolio and sector limits, regime policy, halts and more.

## 6. How a stock gets picked and traded

```
configured universe (config/trading.yaml) ─┐
                                           ├─► session watchlist (frozen before the open)
prior-session scanner top picks ───────────┘                │
                                                            ▼
               strategies (trend following, breakout, momentum, pullback, ...)
                                                            │  BUY / SELL signals with stop and target
                                                            ▼
               risk engine (deterministic; AI code cannot call or override it)
                                                            │  approved, sized order, or a recorded rejection
                                                            ▼
               order gateway → Alpaca paper (entry + protective stop)
                                                            │
                                                            ▼
               shared exit policy: stops, trailing stops, time exits, trend invalidation,
               regime exits, earnings exits
```

* **Scanner** (`backend/scanner/`): screens eligibility (price, liquidity, spread,
  earnings proximity, data quality), finds long setups and ranks them on eight
  objective categories that total 100 points: relative strength, trend, momentum,
  volume, setup count, reward/risk, regime and liquidity. See
  [SCANNER_SCORING.md](SCANNER_SCORING.md). Scanning never places orders.
* **Strategies** (`backend/strategies/library/`): rule-based technical
  strategies. "Confidence" is a heuristic, not a probability.
  See [STRATEGIES.md](STRATEGIES.md).
* **Regime** (`backend/regime/`): a rule-based classification of the overall
  market from index trend, momentum, breadth, volatility and sectors. It can
  only *reduce* exposure.
* **Risk engine** (`backend/risk/`): every order, including AI-adjacent ones,
  goes through it. See [RISK_ENGINE.md](RISK_ENGINE.md).

## 7. Where AI is used, and where it is not

**Short answer: by default, AI does not choose or rank stocks, and it never places
or sizes orders. Picks come from the rule-based scanner and strategies above.**
"AI" in this project means classical machine-learning models (XGBoost gradient
boosting, logistic/ridge baselines) and lexicon-based news sentiment. The one
exception is an **opt-in, paper-only experiment**, the `claude_trader` strategy
(below), which is **off by default**. Unless you turn it on, no large language
model (Claude, GPT or similar) is called anywhere in the system.

### The Claude trader experiment (paper only, off by default)

`claude_trader` is a strategy whose BUY/SELL/HOLD proposals come from the Claude
API instead of fixed rules. It exists to compare an LLM's judgement with the
rule-based strategies on the same paper account. It is not a step toward live
trading.

**What Claude controls (on paper only):**

- once per session, after the close, which of the scanner's top candidates
  (default 20) to propose buying for the next session, with entry, stop and
  target levels, a confidence between 0 and 1, and a short reason;
- whether to close positions that **`claude_trader` itself opened**;
- HOLD for everything else, which is always an acceptable answer.

**What Claude cannot touch:**

- **Position size.** The risk engine sizes and approves every order exactly as
  for any other strategy, and can reject any proposal. Claude never sets a quantity.
- **Limits, halts, the kill switch, the regime policy and the live gate.** None of
  this code changed, and architecture tests enforce that the Claude client
  (`backend/llm/`) cannot reach risk, broker or execution code.
- **Other strategies' positions.** A SELL on a position opened by another
  strategy is dropped; the existing exit path would refuse it anyway.
- **Live trading.** The strategy refuses to act outside paper mode. It makes no
  API call, sends a warning event and holds every symbol.

**How a decision becomes a trade.** In the worker's *market analysis* job, after
the scanner, the system builds a point-in-time snapshot (account, positions,
regime, candidate price statistics, scanner scores, other strategies' signals,
any model forecast with its calibration warning, recent headlines with
sentiment, and Claude's own last 10 decisions and how they turned out), sends it
in one API call and gets back one decision per symbol. Code then checks every
decision:

- the symbol must be one of the candidates sent;
- long only;
- `stop < entry < target`, with finite prices;
- the stop 0.5–4 ATR away;
- no chasing more than 2 ATR above the 20-day average;
- at most `max_new_entries_per_day` BUYs (default 2).

Anything invalid is dropped and logged with the reason. During the next session's
trading cycles the stored decisions become ordinary signals (confidence marked
*uncalibrated*), after re-checking them against the latest completed bar. From
there the regime policy, risk engine, order gateway, protective stops, journal and
reports treat them like any other strategy's. Any problem (no key, API error,
timeout, refusal, truncated or malformed output, budget reached) means HOLD for
that session, and the worker carries on.

**Audit.** Every call is stored with:

- the prompt hash and the full snapshot sent;
- the raw response and the parsed decisions;
- the decisions dropped and why;
- tokens, estimated cost and the model that actually answered.

**Journal → decision chain** shows Claude's reason next to the risk engine's
verdict. **Reports** compare its per-strategy results with the rule-based
strategies. **AI analysis → Claude trader** shows today's decisions, the cost this
month and its wins and losses.

**Turning it on and off.**

1. Add a Claude API key in **Connections → Claude trader**, or set the host's
   `ANTHROPIC_API_KEY`. A saved key takes precedence over the environment variable.
2. Enable `claude_trader` in **Settings** (or set `strategies.claude_trader.enabled: true`
   in `config/trading.yaml`).
3. The worker picks up both changes without a restart. If you edited the YAML
   file directly, restart the worker.

Disable it the same way. Existing positions it opened keep their protective
stops and the shared exit policy.

**What it costs.** Each session makes one call to `claude-opus-5-5` at high effort.
List prices are $4 per million input tokens and $20 per million output tokens,
and thinking counts as output. With the default 20 candidates, expect roughly
$0.10 to $0.40 per session, or a few dollars a month. These figures are an
estimate; the real usage of every call is recorded. Spending is capped:

- at most `max_calls_per_day` calls (default 3) per calendar day;
- no further calls in the month once the estimated spend reaches
  `monthly_budget_usd` (default $25).

**No promise of profit.** Claude's confidence is uncalibrated, it cannot be
backtested (its decisions need live API calls), and it has no track record. Treat
its paper results as evidence to weigh, nothing more.

### Does the worker do it?

Partly. The worker runs the AI code, but its output is informational only:

| AI component | Who runs it | Effect on what gets traded |
|---|---|---|
| **Forecasts** (2/5/10-session direction, return, volatility, adverse move) | the worker's *market analysis* job, through the scanner, for each candidate | **none.** Shown next to scanner picks and on **AI analysis**. The configured `objective-2` scoring gives forecasts 0 points (`backend/scanner/ranking.py`) |
| **Prediction monitoring and drift** | the worker's *market analysis* job | none. Logs each forecast and later scores it against what happened, so you can judge a model before trusting it |
| **Model training** | the worker's weekly *model maintenance* job (off by default; **Settings → Advisory model lifecycle**) or the CLI (`trading ai train-suite`) | none directly. Produces *challenger* models that must pass purged walk-forward validation and calibration checks |
| **Model promotion** | an administrator (**AI analysis → Review**), or opt-in automatic paper promotion with strict gates | none directly. Decides which model's forecasts are displayed |
| **News sentiment** and **event detection** | on demand (AI analysis page, CLI) | none. Used as model features only with `ai.feature_set: tech-sent-v1` |
| **Claude trader** (opt-in, paper only, off by default) | the worker's *market analysis* job, after the scanner | proposes the `claude_trader` strategy's BUY/SELL/HOLD for the next session; the risk engine still sizes and approves every order (see below) |

On a **fresh install there are no trained models**, so forecasts show as
"no calibrated production model". That is expected. Nothing has been trained on
real market data in this repository yet ([ML.md](ML.md)).

### Why it is built this way

Models are probabilistic and can be wrong. The design keeps them advisory until
they have a real, out-of-sample track record. Architecture tests
(`tests/unit/test_architecture.py`) enforce that AI code cannot call the broker or
change risk limits, halts or the kill switch.

### If you want AI to influence picks

That is a product decision, not a configuration switch. It would need code: a
scanner scoring category, or a strategy filter, fed by a promoted model's
calibrated forecast. A reasonable path for the beta:

1. Let paper trading run rule-based to build a baseline track record.
2. Turn on weekly model research in Settings, so challengers train on real stored
   history and their predictions are monitored.
3. Only after a model shows calibrated, drift-free, out-of-sample skill, add it as
   a bounded scoring input. Compare paper results with and without it.

## 8. Site map: which page answers which question

| Question | Page |
|---|---|
| Is it running? What happens next? | **Autopilot** (home): state, next job, today's jobs, first-session checklist, pause/resume |
| What do I own and how is it protected? | **Positions** |
| Why did it buy or sell X? | **Journal**: scanner → signal → risk → order → exit chain for each trade |
| How are strategies doing? Turn one off? | **Strategies** |
| Stop everything | **Risk**: kill switch and halts |
| What did the scanner find for tomorrow? | More pages → **Daily scanner** |
| What do the models say about a symbol? | More pages → **AI analysis** |
| What did today look like? | More pages → **Reports** |
| Is the data and worker healthy? | More pages → **System health** |
| Change limits, strategies, hours or notifications | More pages → **Settings** |
| Replace keys, test notifications | More pages → **Connections** (admin) |
| Who changed what? | More pages → **Audit log** (admin) |

## 9. Beta-testing checklist

1. `python3 scripts/init_env.py`, then `docker compose ... up -d --build`.
2. Sign in, change the password, and (recommended) enrol MFA. Save the recovery codes.
3. Create Alpaca paper keys and connect them in step 3. Confirm the paper equity shown.
4. Optionally add Finnhub for earnings dates. Without it, earnings-proximity
   checks have no data. Price history from Alpaca is enough to trade.
5. Set up at least one notification channel and send a test. Otherwise you will
   not hear about outages.
6. Choose **Conservative**, enable the suggested strategies, then **Start autopilot**.
7. On Home, check that the first-session checklist turns green: account check,
   price history, daily scan. A failure shows its error and retries automatically.
8. After the first session, read **Reports** and the **Journal**, and file anything
   confusing as feedback.

Known limits for beta testers: there is no paper track record yet, and the
default universe is 20 large-cap stocks plus scanner picks. Quiet days without
trades are expected.
