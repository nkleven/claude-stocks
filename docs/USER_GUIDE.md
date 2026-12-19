# Dashboard user guide

This guide walks through using the system from the web dashboard: signing in,
checking the account, reading the daily scanner and AI analysis, following what
the system traded, and stopping trading in an emergency.

New to the system? Read [How it works](HOW_IT_WORKS.md) first. It covers the
setup wizard, what the worker does each day and where AI is used.

It is written for the person operating the dashboard. For installing and
starting the system, see [SETUP.md](SETUP.md). For how the dashboard is built and
secured, see [DASHBOARD.md](DASHBOARD.md).

> Nothing on the dashboard is investment advice. Paper results use simulated
> fills, model outputs are estimates, and the scanner never places orders itself. The
> dashboard has no buy or sell buttons.

## Contents

1. [Before you start](#1-before-you-start)
2. [Signing in](#2-signing-in)
3. [Finding your way around](#3-finding-your-way-around)
4. [Daily routine](#4-daily-routine)
5. [Autopilot: account at a glance](#5-autopilot-account-at-a-glance)
6. [Daily scanner: ranked setups](#6-daily-scanner-ranked-setups)
7. [AI analysis: looking up a symbol](#7-ai-analysis-looking-up-a-symbol)
8. [Trading activity: what happened](#8-trading-activity-what-happened)
9. [Strategies: results and backtests](#9-strategies-results-and-backtests)
10. [Risk: kill switch and halts](#10-risk-kill-switch-and-halts)
11. [Settings: profiles, history and paper reset](#11-settings-profiles-history-and-paper-reset)
12. [What the dashboard cannot do](#12-what-the-dashboard-cannot-do)
13. [Troubleshooting](#13-troubleshooting)

---

## 1. Before you start

The dashboard needs the backend API to be running. With Docker Compose both
start together:

```bash
docker compose --env-file .env -f docker/docker-compose.yml up -d --build
```

Then open **http://localhost:3000** in a browser. Use `localhost`, not
`127.0.0.1`: browsers allow passkeys only on a host name. For a local development setup
(API and frontend started separately) see
[SETUP.md, Option B](SETUP.md#option-b-local-development).

If the page loads but every panel shows an error, the frontend cannot reach the
API. See [Troubleshooting](#13-troubleshooting).

### Roles

Your account has one of three roles. The role is shown in the header next to
your username.

| Role | On the dashboard you can |
|---|---|
| `viewer` | Read operator pages; manage your own password and MFA. Administrative pages stay restricted. |
| `trader` | Everything a viewer can, plus **run the daily scanner**, **pause/resume paper autopilot** and **turn the kill switch on**. |
| `admin` | Everything a trader can, plus **complete first-run setup**, **edit paper settings**, **reset a paper run**, **turn the kill switch off**, **reset an automatic halt** and **send a test notification**. |

Paper autopilot pause/resume is available on Home.
Settings also includes resume after a manual pause or completed reset. Administrators complete
the browser setup wizard before the first resume is allowed.

Routine paper recovery now runs without operator action: a broker outage
pauses new entries and resumes them only after a healthy connection and clean
account check. Manual pauses are preserved. Missing daily bars trigger bounded
repair; unrepaired symbols are skipped rather than stopping the whole app.
An earlier session's daily-loss halt may clear at the next open after clean
pre-open and current account checks. **Drawdown halts and the kill switch still
need an administrator.** Each recovery is recorded and notified.

Engineering [replay and chaos checks](REPLAY.md) exercise this automation
without touching the operator's account. They are not a daily operator task
and do not advance the real paper-validation clock.

Administrators create accounts in **More pages → Users**, with a reason and a
one-time password that must be replaced on first sign-in. Share it privately.
The same page unlocks failed sign-ins and reviews role changes. A role change
signs out the affected user's existing sessions; an administrator cannot change
their own role or remove the last active administrator.

## 2. Signing in

1. Open http://localhost:3000. You are sent to the **ATS dashboard** sign-in page.
2. Enter your **Username** and **Password** and click **Sign in**.

### First sign-in on a new install

A new install has one account: username `admin`, password `ChangeMe-Admin-1!`.

The dashboard opens **Set up paper autopilot** at `/setup`. Its eight steps are:

1. **Password:** replace the default password.
2. **Protect sign-in:** optionally add a passkey (recommended), set up an
   authenticator app by scanning its QR code, or both, and save the ten one-use
   recovery codes outside the browser. If the host requires admin MFA,
   this step cannot be skipped.
3. **Paper account:** choose Alpaca paper or the simulator. Enter only Alpaca
   **paper** keys, review the account switch and type `CONNECT PAPER ACCOUNT`.
   The app checks the account without placing or cancelling orders, then shows
   its equity. Both old and new accounts must have no positions or working
   orders. A verified account starts a separate paper run; old results stay
   archived, not mixed into its baseline.
4. **Data providers:** optionally save additional provider keys. Saved does not
   mean validated online; check data freshness once ingestion has run.
5. **Notifications:** save e-mail or webhook settings and send a test, or
   explicitly skip. A skipped or failed channel is not reported as accepted.
   Without external delivery, use the dashboard to check for failures.
6. **Risk profile:** read the description and exact limits, review the proposed
   changes, then save. Limits cannot exceed the installation's ceilings.
7. **Strategies:** review enabled strategies and their historical backtests.
   None of the three walk-forward-tested defaults passed; this is evidence
   gathering, not a promise of profit. Review changes before saving.
8. **Review and start:** check the account, saved choices and trading hours.
   **Start autopilot** requires a new clean, flat account reconciliation and
   cannot bypass the kill switch, a halt or missing readiness checks.

Progress is saved without storing secret form fields in browser storage.
Reload or sign in again to resume at the first unfinished step. Password changes
and completed MFA enrollment persist, but recovery codes are shown only in
memory: save them before continuing. If another administrator changes a version
or connection, reload and review rather than overwriting their choices.
The worker reloads saved connections and settings without a restart. Starting
does not force an immediate order: entries wait for a scheduled session cycle,
fresh data, an eligible signal and independent risk approval.

Do this straight after the first start, before anyone else can reach the
dashboard. Anyone who signs in with the default first gets to choose the
password.

### Password rules

- At least 12 characters.
- At least three of: lowercase, uppercase, digit, symbol.
- Changing your password signs out your other sessions.
- Ten failed sign-ins in a row lock the account until an administrator unlocks it.

### Staying signed in

- Your session uses a secure browser session cookie, shared across tabs.
  Reloading the page does not sign you out. Closing a tab is not a sign-out;
  browser session-restore settings may also preserve cookies after a restart.
- Sessions also expire after a set time (`ACCESS_TOKEN_MINUTES`, 60 minutes by
  default). When yours expires, the next request sends you back to the sign-in
  page.
- **Sign out** in the header ends this browser's session; other devices stay
  signed in. **Account security → Sign out everywhere** ends every session and
  revokes every API token issued to you. If the server cannot be reached, an
  error is shown rather than claiming sign-out.
- **Account security** in the header changes your own password, adds and
  removes passkeys, sets up an authenticator app, and replaces recovery codes
  after a fresh password/authenticator check.

**Passkeys.** Choose **Sign in with a passkey** on the sign-in page: your
device asks for your fingerprint, face or PIN, and you are signed in without a
username, password or code. A passkey counts as two-factor sign-in, including for
administrator actions when the host requires admin MFA. Passkeys can be stored on
this computer (for example Windows Hello), a phone, or a password manager that
syncs them. Browsers allow passkeys only on `localhost` or an HTTPS host name,
never on an IP address such as `127.0.0.1`. A passkey is tied to the address it
was made at, so one added at `http://localhost:3000` does not work at the
host's HTTPS name: add one there too. Removing a passkey needs your password and
signs out your other sessions.

**Authenticator app.** Scan the QR code shown during setup with an app such as
Microsoft Authenticator or Google Authenticator. If you cannot scan it, open
**Can't scan the code?** for the text setup key.

With two-factor sign-in enabled, password sign-in also needs an authenticator
code or a recovery code; sign in with your passkey instead if you have one.
If you lose your passkeys or authenticator, a saved recovery code works there instead. Each recovery
code works once; keep the ten codes shown during enrollment somewhere safe,
outside this browser. An administrator can reset MFA if no recovery codes remain
([recovery procedure](RUNBOOK.md#6-lost-mfa-device)). Always use HTTPS for remote
access; plain-HTTP LAN addresses cannot carry these secure session cookies.

## 3. Finding your way around

The header holds the main navigation:

| Link | Use it to |
|---|---|
| **Autopilot** | Pause/resume, check jobs, account risk and paper results, read today's explained fills and alerts |
| **Positions** | Inspect broker-recorded protection, planned exit levels, risk multiple and daily price history |
| **Journal** | Filter trades and read the complete recorded decision chain; explicitly select an archive or export a filtered page |
| **Daily scanner** | See today's ranked setups and run the scanner |
| **AI analysis** | Look up a symbol's model prediction and news sentiment |
| **Trading activity** | Review trades, orders, reconciliations, notifications and worker jobs |
| **Strategies** | Compare realized results and backtests per strategy |
| **Risk** | See limits and risk decisions; use the kill switch |
| **Settings** | Review paper limits, profiles, strategies and version history; reset a paper run; test e-mail |
| **Market regime / Paper validation** | Read descriptive market policy and every minimum evidence criterion |
| **System health / Reports** | Check exact-leader heartbeat, data freshness and job failures; read daily/weekly/monthly records |
| **Connections / Users / Audit log** | Administrator-only encrypted connections, reasoned user management and read-only event history |
| **Glossary / Help** | Explain trading terms and recover from common errors without a command line |

Frequent pages stay visible; **More pages** opens the rest.

On the right of the header:

- **Mode badge.** Green `paper mode` is normal. A red `LIVE trading` badge means
  the system is configured for real money. If it reads `LIVE trading (orders
  blocked)`, live mode is set but the live-trading setting is off, so no orders go out.
- **Username · role.**
- **Account security**, a **Theme** choice (Device, Light, Dark) and **Sign out.**

### Reading the figures

- **"—"** means the value is missing or not yet known. It never means zero.
- Win rates always come with their sample size (for example "60% of 5"). Treat
  small samples with care.
- Anything labelled **synthetic** comes from generated test data, not the
  market.
- The header says **Live updates connected** when changes refresh automatically.
  If the connection fails, pages fall back to their usual periodic refresh;
  unsaved settings are not overwritten.

## 4. Daily routine

A suggested routine for checking the system once a day after the US market
close:

The paper worker now starts with the Docker stack automatically. An autopilot
pause stops new entry submissions, not exits: the worker continues managing
positions, reconciling and preparing reports. It survives worker restarts.
The API's `running` state describes requested operation, not proof that the
host is alive; check worker jobs and liveness too.
`halted` means an existing risk halt or kill switch needs administrator review.
Resume does not clear either. Already-submitted entry orders may still fill
while paused; their protective stops stay active.

1. **Autopilot.** Read the large state card and next job. Market closed is
   normal outside a session. A running request is not proof of worker health.
   For a halt or kill switch, follow [Risk](#10-risk-kill-switch-and-halts).
2. **What happened today.** Read fills, their strategy/risk explanation and
   operational alerts. Check today's job timeline for failed or missed jobs.
3. **Reports.** Read the daily digest, including P&L versus SPY, exits, failures
   and the provisional next watchlist. Weekly/monthly digests summarize the same
   evidence over their periods. Missing e-mail does not mean nothing happened:
   reports remain viewable and downloadable here.
4. **System health, when needed.** Check exact-leader progress, clean account
   reconciliation, data freshness and job failures. Read an error's explanation
   and linked runbook rather than repeatedly pressing Start or Resume.

The scanner, Journal and risk decisions provide detail when a trade needs
investigation; they do not need daily manual approval. Routine host backups
are automatic on the production stack. Their independent restore checks and
off-site recovery procedures are in the [host guide](DEPLOYMENT_NUC.md#14-off-site-backups).

## 5. Autopilot: account at a glance

**State card:**

| Badge | Meaning |
|---|---|
| **Running** | Entries may be considered; every order still needs risk approval. |
| **Paused** | New entries are paused. A trader can resume with a reason once setup is ready. |
| **Halted** | Read the reason and Risk page. Resume never clears a halt or kill switch. |
| **Market closed** | No entries now; the card shows the next open. |
| **Stopped** | The worker cannot currently operate; read the reason and check setup/health. |

**Pause entries** preserves managed exits and protective stops. Previously
submitted orders may still fill. Use the separate kill switch for an emergency.
Paper daily-loss halts may recover after clean next-open checks; drawdown and
kill-switch recovery still require an administrator.

**Tiles:**

| Tile | Shows |
|---|---|
| Equity | Account value at the last broker snapshot, with its time |
| Today's P&L | Equity change from the stored daily reference |
| Run P&L versus SPY | Current-run equity change, its return and SPY's comparable return |
| Open risk / budget | Estimated loss to known stops plus pending entries, against the configured budget |
| Open positions | Current positions out of the configured maximum |
| Paper validation | Days and closed trades toward the program; simulator practice never counts |

Unknown protection counts conservatively as full position value where priced.
An uncertain or unpriced risk total is **missing**, never zero. Check the
protection warning and trading records before interpreting it.

**Equity against SPY.** The solid line is this paper run; the dashed line is
SPY scaled from the same first snapshot. Shading to the stored peak is drawdown.
Hover or focus the chart, or open **Show as table**. Missing benchmark history
stays missing, not zero. Deposits/withdrawals can affect equity P&L.

**Today's jobs** distinguishes done, running, failed, upcoming and missed slots,
including retries. A missed slot is not a successful run. **What happened
today** explains fills with strategy, scanner evidence where recorded, risk
decision, planned stop/target and exit reason. Warnings can concern the whole
paper service rather than only this account. No records yet means there is no
evidence to show; the empty state gives the next scheduled cycle when known.

## 6. Daily scanner: ranked setups

The scanner ranks up to 20 US stocks each day from completed daily bars. It is
**analysis only**: it never places orders itself, and its suggestions are not
trade recommendations.

The separate paper autopilot now uses eligible scanner candidates in the
**next session's watchlist**. The default combines them with the static universe,
with at most 20 scanner symbols. Candidates must meet the scanner's minimum
score, have explicit tradability evidence and no earnings exclusion. The risk
engine still decides whether any new signal can become an order.

The watchlist freezes once per session, before the first cycle's news refresh.
Only a scan for the previous trading session completed before this session
opened is eligible. A missing, failed, old or late scan causes a notification
and a static-universe fallback; it never reuses a stale scan. A current scan
with no eligible candidates leaves scanner-only mode empty. Existing positions,
exits and protective stops are still managed, including symbols no longer on
the watchlist. Intraday scans and universe setting changes cannot rewrite it.

The read-only `/api/v1/autopilot/watchlist` endpoint exposes the frozen selection
and reasons; entry orders and their protective legs include its ID and, when
applicable, the scanner candidate ID. A dedicated dashboard control is still
pending in this delivery series.

### Check that the scan is current

The **Scanner status** panel shows:

- **Market**: open or closed now.
- **Last completed session**: the trading day the next scan will use.
- **Last successful scan** and **Last attempt**, with their run numbers.
- **Current data freshness**.

If **Last successful scan** is older than **Last completed session**, the
scheduled scan has not run yet or failed. Look at **Last attempt** for its
status.

Below that, the **market regime** summarizes conditions: the trend of SPY, QQQ
and IWM, the VIX close, and the share of stocks above their 50-day average.
Breadth is measured on the configured universe only, not the whole exchange.

> If you see the red message **Unexpected scanner safety status**, stop and tell
> an administrator. The scanner is expected to report execution as disabled.

### Run the scanner yourself (trader or admin)

1. Click **Run daily analysis**.
2. Wait. The button reads **Running scan...** until it finishes.
3. A message such as `Scan #42: succeeded. No orders were placed.` appears, and
   the results below switch to that run.

Notes:

- A manual run during market hours still uses the **last completed session**,
  never today's unfinished bar.
- If a scan already exists for that session, no new scan runs: you are shown
  the existing run instead. To compute it again, tick **Recompute existing
  daily session** before clicking. The new run is added; old runs are kept.

### Read the results

The **Latest scan** panel starts with the run's summary:

- A badge: **Historical daily analysis - not live**, or **SYNTHETIC - not market
  results** if test data was used.
- **Universe**, **Eligible**, **Candidates** and **Duration**.
- **Exclusions**: how many stocks were dropped and why.

Watch the run status messages:

| Status | Meaning |
|---|---|
| `succeeded` | The configured universe was fully covered. |
| `partial` | Coverage was incomplete. Some stocks may be missing from the ranks. |
| `running` | Not finished. Click **Refresh scan** later. |
| `failed` | Do not rely on any rows shown. |

**Candidate table.** Each row is one ranked stock. The main columns:

| Column | Meaning |
|---|---|
| Rank, Score | Position and ranking score. The score ranks stocks against each other. It is not a probability of profit. |
| Strategy | The strategy that qualified the setup |
| RSI 14, ADX 14, Relative strength, Volume ratio | Technical indicators |
| Expected return / Probability up (5 sessions) | Model forecasts, which are estimates |
| Entry, Stop, Target, Reward / risk | The setup's levels |
| Suggested shares, Position value, Dollar risk | Hypothetical sizing for an empty reference account, not your own balance |
| Next earnings / sessions | Upcoming earnings date and how many sessions away |
| Flags, Reason | Warnings and why it was selected |

Use the filters above the table to narrow it down: **Symbol or company**,
**Strategy filter**, **Minimum score**, **Sort by** and **Direction**.

**Candidate detail.** Click a symbol in the table to open its detail panel:
price chart, score breakdown by category, hypothetical risk sizing, earnings and
events, strategy signals, forecasts for each horizon, a rule-based summary, and
how its rank moved over earlier scans. Click **Close detail** to return.

### Earlier scans

The **Scan history** panel lists stored runs. Filter by **From session**,
**Through session** and **Run status**, and page with **Previous runs** /
**Next runs**. Click **View run #N** to show that run's results.

**Universe evaluations and exclusions** lists every stock the run looked at,
with its status and the reasons it was or was not selected. Type a status such
as `ineligible` in the filter to see only those.

**Performance and validation** shows how well forecast models have done once
outcomes are known (Brier score: lower is better). Strategy backtests listed
here are separate simulations, not proof that scanner picks work.

More detail: [DAILY_SCANNER.md](DAILY_SCANNER.md),
[SCANNER_SCORING.md](SCANNER_SCORING.md).

## 7. AI analysis: looking up a symbol

Models produce probabilities and estimates with known error. They never place
orders or change risk limits, and every model-driven trade still passes the
risk engine. The optional Claude trader (below) is the only place an AI proposes
trades, and only on the paper account.

### Analyze a symbol

1. In **Symbol analysis**, type a ticker (for example `AAPL`).
2. Choose a **Production model** from the list.
3. Click **Analyze**.

The result shows:

- **Probability** (and whether the model is *calibrated*), **Score** or
  **Estimate** with an 80% interval, depending on the model.
- **Latest bar**: the date of the data used, marked `fresh` or **STALE data**.
  Do not rely on a stale prediction.
- **Meaning**: a plain-language reading of the number.
- **Warnings**, if any.
- **Explanation (feature contributions)**: click to see which inputs pushed
  the prediction up or down.
- **News sentiment**: a summary of recent articles and detected events.

If the model list is empty, no model has been trained or promoted to production.
Missing model advice never becomes a made-up prediction and does not bypass
strategy or risk checks. In **Settings**, optional **weekly paper model research**
trains the 2/5/10-session suite from fresh stored data after ingestion and reports.
It is off by default. Every trained version starts as a challenger; missing data
is reported, not invented. The job runs after the first session of each week
(normally 18:15 New York time), or catches up after a later completed ingestion.

**Automatic paper promotion** is a separate, default-off opt-in. It requires a
human-established champion, real recognized market-provider provenance (CSV and
unknown sources require human review), persistent artifact signing, passed
validation, identical purged out-of-sample comparison data, and improvements
**beyond** the configured margin in both calibration error and Brier score.
The champion needs enough resolved monitoring observations; neither model may
have a drift alert. Regression models remain challengers for human review because
probability calibration and Brier score do not apply to them.

An administrator can **Review** a model's validation, comparison and history,
give a reason, approve a validated challenger, and promote it only after a won
comparison. **Restore previous paper champion** is a one-click, audited rollback
of the reviewed champion; a stale selection is refused. Paper controls refuse live
mode. All model outputs stay advisory; promotion cannot change any risk limit.
System health and the audit log explain skipped training or refused promotion.
Advanced research details remain in [ML.md](ML.md).

### Claude trader (experimental, paper only)

The **Claude trader** panel at the top of this page reports on the opt-in
`claude_trader` strategy. When it is on, Claude reads a snapshot of the market
once per session, after the close, and proposes BUY, SELL or HOLD for each
candidate. The panel shows:

- **Status**: enabled or disabled, paper only, whether an API key is saved, and
  the model and effort in use.
- **Today's decisions**: each symbol's action, entry/stop/target, confidence and
  Claude's reason. Decisions that code rejected are listed separately, with the
  reason they were dropped.
- **Cost**: month-to-date estimated spend against the monthly budget (default $25).
  Once the budget is reached, no more calls are made until next month.
- **Results**: its paper trades, wins, losses and realized P&L.

**What Claude controls.** On the paper account only, Claude can:

- propose a few new entries per session (default at most 2), with stop and
  target levels;
- close positions that `claude_trader` itself opened.

**What it cannot touch.** Claude cannot:

- size an order;
- change risk limits, halts or the kill switch;
- close another strategy's positions;
- trade in live mode.

Every proposal still goes through the risk engine. **Journal → decision chain**
shows Claude's reason next to the risk engine's verdict, and **Strategies**
compares its results with the rule-based strategies.

**To turn it on (administrator):**

1. In **Connections → Claude trader (paper only)**, paste a Claude API key from
   the Claude Console and click **Save**. Alternatively, the host can set
   `ANTHROPIC_API_KEY`.
2. In **Settings**, enable the `claude_trader` strategy and save.
3. The worker picks up both changes without a restart. If you edited
   `config/trading.yaml` by hand, restart the worker.

**To turn it off,** disable the strategy in **Settings**, or remove the key in
**Connections**. With no key, it holds everything. Positions it already opened
keep their protective stops and the normal exit rules.

**Costs.** Expect roughly $0.10–0.40 per session with the default settings,
billed by Anthropic to the key's account. The figures shown are estimates from
recorded token usage. Check your Anthropic Console for the actual bill. There
is no promise of profit: Claude's confidence is uncalibrated and it has no
track record.

### Models and events

- **Models** lists every registered model: status, target, algorithm, skill,
  whether it **passed** validation, and whether it was trained on **synthetic**
  data.
- **Detected events** lists news-driven events per symbol, such as earnings
  surprises or guidance changes, with direction (▲ positive / ▼ negative) and
  confidence.

## 8. Trading activity: what happened

Five tabs:

| Tab | Use it to |
|---|---|
| **Trades** | Follow each trade from entry to exit: status, entry and exit prices, exit reason (stop, target...) and realized P&L. |
| **Orders** | See each order sent to the broker: side, leg (entry, stop, target), type, status, fill and any broker error. |
| **Reconciliations** | Check that the system's records match the broker. Look at **Discrepancies** and **Halt**. |
| **Notifications** | See every alert. Use **Delivery status** to show only `failed` e-mails, for example. Hover over a title to read the full message. |
| **Worker runs** | See the background jobs (ingestion, trading cycles, reconciliation, reports) and any errors. |

**Checking why an alert was not e-mailed:** on **Notifications**, the
**Reason** column explains `skipped` (e-mail not configured or filtered out)
and `suppressed` (duplicate or rate limit). See
[DASHBOARD.md, Notifications](DASHBOARD.md#notifications) for the rules.

## 9. Strategies: results and backtests

The new paper-performance API also reports modeled after-cost expectancy,
profit factor and realized drawdown with an honest sample count. Optional
auto-bench (off by default) blocks new entries after at least 20 priced closed
trades show negative expectancy or excessive drawdown; exits/stops continue.
Traders and administrators can clear a bench, with an audited reason and a fresh review
sample. The **After-cost paper evidence and auto-bench** panel shows these
controls and keeps simulator practice separate from brokerage paper results. See
[STRATEGIES.md](STRATEGIES.md#paper-performance-and-optional-auto-bench).

- **Realized results** shows, per strategy, the number of trades, open and closed
  trades, win rate (with sample size), total and average P&L, and how trades
  exited. The panel title says whether the results are from paper or live trading.
- **Backtests** lists simulation runs: period, total return, Sharpe ratio, max
  drawdown, trade count and verdict. Runs marked **synthetic** used generated
  data and are not market results. Research backtests are separate from routine
  autopilot operation; absent results are not replaced with sample profits.
- **Strategies** lists each strategy, its version, whether it is **enabled**, its
  timeframes and a description.

Administrators can **Review: disable/enable** a strategy, inspect the exact
versioned change, give a reason and save. This changes new signals, not existing
protective exits. Enabling the configuration does not silently clear a bench;
**Resume benched ...** is a separate, typed human review. Allocation and risk
ceilings are never raised by a bench resume.

## 10. Risk: kill switch and halts

### Reading the page

| Tile | Shows |
|---|---|
| Kill switch | `off`, or **ON** with reason, who and when |
| Automatic halt | `none`, or **HALTED** with reason and time |
| New entries | allowed / blocked |
| Daily loss, Drawdown | Current values against their reference |
| Gross exposure | Total position value and number of positions |

**Limits in force** shows the effective, hot-reloaded paper limits, with
the config's fingerprint. **Recent risk decisions** lists every proposed order
the risk engine checked: approved or rejected, the approved quantity against the
requested one, the limit that cut the size (**Binding limit**) and any
**Failed checks**.

### Stopping all new trades: turn the kill switch on (trader or admin)

Use this whenever something looks wrong: unexpected orders, bad data or a broker
problem.

1. Go to **Risk → Controls**.
2. Type a **Reason** (at least 3 characters), for example `broker returning bad prices`.
3. Click **Activate kill switch**.

All new orders are blocked, including application-submitted closes. Existing
broker-held protective orders remain in place; verify them rather than assuming
the account is protected. A critical notification is sent. To stop only entries
while continuing managed exits, use **Pause entries** on Home.

### Resuming: turn the kill switch off (admin only)

1. Go to **Risk → Controls**.
2. Click **Turn kill switch off** and read the modal's consequences.
3. Give a **Reason** and type `RESUME TRADING` exactly.
4. Click **Confirm action**. An error keeps the modal open; check the current
   account/control state before retrying.

Traders and viewers see *Only an administrator can turn the kill switch off*.

### Resetting an automatic halt (admin only)

The system halts itself when the daily loss or drawdown limit is breached.
Find out why before resetting: check the halt reason on the Risk page, and the
trades and notifications in Trading activity.

1. Go to **Risk → Controls**.
2. Click **Reset the halt**, then give a **Reason** and type `RESUME TRADING`.
3. Click **Confirm action**. Other controls and all risk checks still apply.

## 11. Settings: profiles, history and paper reset

**Settings** (`/config`) is readable by everyone. Only an administrator can save
changes, roll back a version or reset a paper run. All changes require a reason
and are audited. In live mode the editor is read-only; none of these actions
changes trading mode or authorizes live orders.

### Choose and review settings

Choose a preset or edit individual limits, strategy switches, the universe
mode and scanner cap, trading hours, recovery/auto-bench options or notification
filters. **Review changes** shows the old and new values. Check the diff,
enter a reason and confirm. If someone saved another version, reload and
review again rather than overwriting it.

| Preset | Risk per trade | Positions | Daily loss | Drawdown | Gross exposure |
|---|---|---|---|---|---|
| Conservative | 0.25% | 3 | 1% | 5% | 80% |
| Balanced | 0.5% | 5 | 1.5% | 8% | 80% |
| Active | 0.5% | 8 | 1.5% | 8% | 60% |

Conservative reduces position risk and tolerates less loss; Balanced restores
the installation defaults; Active allows more, smaller positions with a lower
aggregate exposure cap. These are limits, not targets or promises of return.
The page shows every preset's exact limits. A more restrictive installation
caps presets and identifies the capped fields. The reviewed installation
ceiling permits eight positions, while the default remains five.

The worker uses a saved version at its next tick; work already in progress
finishes with its recorded configuration. Today's frozen watchlist is not
replaced midway through a session. Disabling a strategy stops its new entries,
not management of existing positions or protective stops. Re-enabling an
automatically benched strategy requires the explicit **resume benched** choice;
a settings rollback alone never clears a bench.

**Version history** keeps who changed what and why. Preview a rollback and
confirm it with a new reason. A rollback creates another version; it does not
erase history. Limits remain within installation and hard-coded ceilings.

### Start a separate paper run

This is not a way to undo losses or replenish broker cash. It closes the current
paper episode and starts new measurements without mixing its results with the
archived run.

1. Review the paper account and halt reason. The kill switch must be reviewed
   separately; reset cannot turn it off or bypass it.
2. Open **Reset paper account**, supply a run label and reason, and read the
   effects. Type `RESET PAPER ACCOUNT` exactly.
3. Confirm. New entries are blocked while orders are cancelled, positions are
   closed through the risk engine and the account is checked.
4. After completion, review the new run and explicitly **Resume autopilot**.

Existing records remain archived. Performance, equity, reports, strategy
samples and paper-validation duration/trades start separately for the new run.
Cash, configured limits and automatic strategy benches are not reset.
Positions require an open market and accepted risk checks. Externally opened
fractional or short positions must first be closed in the paper broker's
dashboard; the app does not invent an entry or P&L for external positions.

If reset stops, entries remain blocked and Settings shows the pending request
and error. Review account protection and broker health, then retry that same
request. Broker stop cancellation and closing submission are not atomic:
an outage between them can leave a position without its stop and needs prompt
review. A failed reset is not reported as completed, and retry after archival
does not create another run. See [the reset incident runbook](RUNBOOK.md#11-paper-account-reset-is-unfinished).

### Connect and test notification delivery (admin only)

In **Connections**, save e-mail or open **Webhook delivery** for Slack, Discord,
an ntfy topic URL, Pushover or a generic JSON receiver. Supply a reason. The
entire replacement, including optional authorization, is encrypted; secrets
are never loaded back into the form. Use a destination you trust with account
and trade summaries. Pushover needs its application token and user key; ntfy
uses the topic URL and optional `Bearer ...` authorization. Never enter broker
or SMTP credentials as webhook authorization.

Only public HTTPS destinations on port 443 are supported. Redirects,
localhost/private/metadata addresses and DNS changes to a private address are
refused. Send a test and check its destination. "Accepted" means the service
accepted the request, not that a person read it. Partial delivery names the
successful channels and reports the failed channel separately.

In **Settings → Notification routing**, choose channels per event and review
the difference before saving. An unchecked channel receives nothing for that
event; a selected but unconnected channel cannot deliver. Missing overrides
retain all configured channels. Tests check every configured channel,
regardless of event routing. Each channel has its own outage circuit, so a
failed webhook cannot prevent working e-mail.

## 12. What the dashboard cannot do

The paper dashboard deliberately does not offer:

| Task | Where to do it |
|---|---|
| Place, change or cancel an order | Not available. The system trades on its own, within the risk limits. |
| Change trading mode | Not available in the paper settings editor |
| Discretionary buy/sell buttons or raised risk ceilings | Not available |
| Same-account broker key rotation while positions are open | Not supported by the flat-account connection activation flow |
| Unrestricted model promotion | Not available. Optional paper promotion has strict evidence gates; it cannot establish the first champion or promote regression/unknown-source models automatically |

### Read and recover from the browser

**Positions** shows the last reconciled account, not live quotes. An original
stop plan is not a confirmed working stop. A red protection warning, stale
account check or ambiguous trade match requires review in the paper broker's
dashboard. Mini charts have daily-close tables. The nearest price rule is not
a prediction; earnings, time, regime or trend rules can exit earlier.

**Journal** filters by symbol, strategy, state and entry dates. Each trade
expands into its recorded scanner/watchlist, signal, every risk check and value,
order/fill history and exit reason. Missing evidence is called missing. Choose
an archived paper run explicitly; archives are never added to current results.
CSV exports only the displayed filtered page, labeled with its run.

**System health** distinguishes an active leader report from merely requesting
Running. Its timestamp and exact current lease must both be valid. A closed
broker circuit is not a new account check; an API provider circuit is not the
worker's circuit. Check reconciliation discrepancies, per-symbol daily
freshness and failed jobs as well. Unknown never means healthy.

**Reports** opens stored daily reports or a weekly/monthly summary for a
selected period. The daily report appears after its scheduled post-close job.
Read or download the plain-language digest, or exact JSON for its evidence.
It explains entries/exit reasons, linked scanner/risk decisions, rejected
checks, alerts/jobs and the provisional next-session watchlist. SPY comparison
uses matching observed account snapshots; missing or synthetic benchmarks
are labeled. Current open risk uses the latest snapshot and working orders;
historical working-order state is not invented. Daily digests are e-mailed
after the report job; the last session of a week/month also sends that period's
digest, subject to your routing and delivery limits. Short channel limits show
a truncation notice pointing back to Reports. **Paper validation** displays every criterion,
with honest missing-data/sample counts; simulator practice never counts.

**Connections** lets an administrator replace encrypted provider, e-mail or webhook
details and send a delivery test. Supply a reason; the worker reloads without
a restart. Broker activation is more consequential: both old and new accounts
must be flat, typed confirmation archives the old run and starts a new baseline.
It is not a way to rotate keys around an open position.

**Audit log** is administrator-only, filterable and read-only. Use **Glossary**
or a term's question mark for definitions. **Help** explains failed requests,
stale workers, conflicts and halts with links to the incident runbook.

## 13. Troubleshooting

| Symptom | What to check |
|---|---|
| Page loads, every panel shows an error | The API may be unreachable. Open **Help**, then ask the installation owner to check the secure proxy and API. Do not retry unconfirmed destructive actions blindly. |
| Sent back to the sign-in page | Your session expired or was revoked. Sign in again. |
| "account is locked" on sign-in | Ten failed attempts. Ask an administrator to unlock the account. |
| Setup says the vault is unavailable | The host needs a persistent encryption key shared by API and worker. Ask the installation owner; do not enter credentials until this is fixed. |
| Paper account will not connect | Use Alpaca paper keys. If the account holds positions or working orders, setup lists them and asks whether to close them: approving (typing `FLATTEN PAPER ACCOUNT`) cancels every open order, including protective stops, and closes every position at market, paper money only. It works only while the US market is open, and not for the account the active paper run uses (use **Reset paper account**). Declining closes nothing; you can also close them in Alpaca's paper dashboard. |
| Setup reports a version conflict | Another operation changed the saved state. Reload and review the current choices before retrying. |
| Stuck on **Password** or **Choose a new password** | The account has a default or one-time password. Change it to continue, or click **Sign out**. |
| Lots of "—" on Autopilot | Current-run account or benchmark evidence is missing. Check reconciliation and **Trading activity → Worker runs**; missing never means zero. |
| Header says live updates unavailable | Periodic refresh is active. If it persists, see [live dashboard updates](RUNBOOK.md#live-dashboard-updates). |
| Scanner shows **No completed scan available** | No scan has run yet. Click **Run daily analysis** (trader or admin), or wait for the scheduled post-close run. |
| **Run daily analysis** returns an old run number | A scan already exists for that session, so it is shown instead. Tick **Recompute existing daily session** to run again. |
| AI analysis has no models | No model is in production. Missing advice is not a prediction; model research/maintenance is separate from the daily paper routine. |
| Notifications show `skipped` | E-mail is not configured or the event kind is filtered out. See the **Reason** column. |
| Buttons for the kill switch or scanner are missing | Your role is `viewer`. |

For operational incidents (broker outage, reconciliation discrepancies, data
failures) see [RUNBOOK.md](RUNBOOK.md).
