# Data Providers and API Keys

The system never ships or fabricates market data. All data comes from providers you
connect with your own credentials, or from CSV files you supply.

A provider is enabled only when its key is set. Which provider serves each kind of
data is chosen in `config/trading.yaml` under `data.routing`; switching provider is a
config change, not a code change.

> **Status:** every provider client is implemented and tested against mocked HTTP
> responses that follow the provider's documented response format. None has been
> exercised against the live service yet (the build environment had no network
> access to these hosts and no keys). Before relying on a provider, run the checks in
> [Verifying a provider](#verifying-a-provider).

## Summary

| Provider | Env vars | Used here for | Auth method |
|---|---|---|---|
| Alpaca Market Data | `ALPACA_API_KEY_ID`, `ALPACA_API_SECRET_KEY`, `ALPACA_DATA_FEED` | bars (raw / split / split+dividend), latest quotes (bid/ask), news | headers |
| Polygon.io | `POLYGON_API_KEY` | bars (raw / split only), NBBO quotes, news (with Polygon insights), financial statements with filing dates, instrument reference data incl. delisted tickers | `Authorization: Bearer` header |
| Finnhub | `FINNHUB_API_KEY` | earnings calendar (estimates/actuals, before/after market), company news, last-price quotes, company profile, candles (paid plans) | `X-Finnhub-Token` header |
| Alpha Vantage | `ALPHA_VANTAGE_API_KEY` | economic series (CPI, Fed funds, unemployment, payrolls, GDP, Treasury yields), news with sentiment scores, earnings history, financial statements, daily bars | `apikey` query parameter (redacted from all logs and errors) |
| CSV files | `CSV_DATA_DIR` | bars from files you provide | local files |
| SEC EDGAR | `SEC_EDGAR_USER_AGENT` | filing metadata (form, 8-K items, acceptance time) and filing documents for sentiment | none (a User-Agent naming you is required) |

Default routing (`config/trading.yaml`): bars, quotes, news → Alpaca; earnings →
Finnhub; financial statements and instrument metadata → Polygon; economic series →
Alpha Vantage. With only an Alpaca key you get bars, quotes and news; the other
capabilities report "not configured" until their keys are added.

Plan limits and entitlements change; check each provider's pricing page. Set your
plan's request rate in `data.rate_limits_per_minute` and your plan's latency in
`data.provider_latency` (the trading loop will not act on data marked `delayed`).

## Getting keys

1. **Alpaca** — create an account at alpaca.markets, open the *Paper Trading*
   dashboard and generate API keys. The same key pair works for market data. The
   free data plan gives real-time IEX quotes/bars (IEX volume only, roughly a few
   percent of consolidated volume) and delayed consolidated (SIP) data; set
   `ALPACA_DATA_FEED=iex` or `delayed_sip`. `sip` needs a paid data subscription.
   Paper-trading broker keys are reused in Phase 6; **live** keys will be separate
   settings and are never needed for market data.
2. **Polygon.io** — sign up at polygon.io and copy the API key from the dashboard.
   Free plans are rate-limited (5 requests/minute) and delayed; financials and
   reference data are available on most plans. Polygon aggregates are
   *split-adjusted only*: route bars to Polygon only with `bar_adjustment: split`
   or `raw`.
3. **Finnhub** — sign up at finnhub.io and copy the API key. The earnings calendar
   and company news are on the free tier; stock candles require a paid plan.
4. **Alpha Vantage** — request a key at alphavantage.co. The free tier allows very
   few requests per day (25 at the time of writing); the adjusted daily series
   (`TIME_SERIES_DAILY_ADJUSTED`) is a premium endpoint. Economic series are on
   the free tier and are cheap to keep current (a few calls per day).

5. **SEC EDGAR** — free, no account or key. The SEC's fair-access policy requires
   every automated client to send a User-Agent with a name and contact e-mail
   address and to stay under 10 requests per second. Set
   `SEC_EDGAR_USER_AGENT="Your Name or Company you@example.com"`; the client
   refuses to start without it and is limited to `ai.sec_edgar.requests_per_second`
   (default 5). Endpoints: `www.sec.gov/files/company_tickers.json` (ticker →
   CIK), `data.sec.gov/submissions/CIK##########.json` (recent filings; about the
   last 1,000 per company — older pages are not read) and
   `www.sec.gov/Archives/...` (primary documents, downloaded only for scoring,
   capped at `ai.sec_edgar.max_document_bytes`, never stored).

Put keys in `.env` (git-ignored) or your secrets manager — never in the repository,
`config/trading.yaml`, or command lines that end up in shell history.

## Point-in-time handling per provider

| Data | Becomes "available" at | Estimated? |
|---|---|---|
| Daily bar | the session's close (13:00 ET on early-close days) | no |
| Intraday bar | bar start + bar length | no |
| News | `published_at` (never earlier than ingestion if the provider's time is in the future) | no |
| Polygon financials | the day after `filing_date` (filing time of day unknown) | no |
| Alpha Vantage financials | period end + 45 days (quarterly) / + 90 days (annual) | **yes** — the API gives no filing date |
| Alpha Vantage economic series | observation date + a conservative release lag per series (e.g. CPI +45 days, GDP +125 days) at 08:30 ET | **yes** |
| Alpha Vantage news times | interpreted as US/Eastern, which can only make an item available *later* than reality, never earlier | — |
| SEC filing | EDGAR acceptance time, read as US/Eastern (EDGAR writes it with a `Z` but its indexes show the same clock time as Eastern; Eastern is never earlier under either reading) | no |
| Earnings actual (event detection) | report date at 09:30 ET (before open), 16:00 (during market), 18:00 (after close) or 23:59 (unknown) | **yes** |

Estimated availability is stored with `available_at_estimated = true` so analyses can
exclude or treat it separately.

Economic series and financial statements are stored *first-seen wins*: later
revisions do not overwrite the value that was known at the time.

## CSV files

`CSV_DATA_DIR` points to a directory of files named
`<SYMBOL>_<TIMEFRAME>_<ADJUSTMENT>.csv`, for example `AAPL_1Day_all.csv`,
`MSFT_5Min_raw.csv`. Timeframes: `1Min, 5Min, 15Min, 1Hour, 1Day`; adjustments:
`raw, split, all`.

* Daily files: column `date` (YYYY-MM-DD, the session date).
* Intraday files: column `timestamp`, ISO 8601 **with UTC offset**, bar *start* time
  (e.g. `2024-01-02T09:30:00-05:00`). Timestamps without an offset are rejected.
* Required columns: `open, high, low, close, volume`. Optional: `vwap, trade_count`.

Rows are validated exactly like provider data; invalid rows are rejected and listed
in the ingestion run.

```bash
trading ingest bars --provider csv --symbols AAPL --start 2015-01-01
```

## Survivorship bias

`instruments` keeps delisted securities and `universe_memberships` stores dated
membership so a backtest can use "what was in the universe on that date". The
default universe in `config/trading.yaml` is a static list of today's large caps:
backtests over it **are** subject to survivorship bias and Phase 3 reports will
say so. To remove the bias, load historical constituents (e.g. from a vendor's
index-membership dataset) into `universe_memberships` and ingest the delisted
names' history (Polygon reference data lists delisted tickers).

## Verifying a provider

After adding a key (`.env`, then restart the API):

```bash
trading config-check          # key detected? routing as expected?
trading providers             # capabilities and circuit-breaker state, no secrets shown
trading ingest bars --symbols SPY --start 2024-01-02 --end 2024-01-31
trading coverage              # expect 21 daily bars for January 2024
trading gaps SPY 2024-01-02 2024-01-31
```

Then compare a few stored closes against the provider's own website or another
source, and check the ingestion run (`GET /api/v1/ingestion/runs`) for rejected rows
or warnings. Repeat with `ingest news`, `ingest earnings`, `ingest financials`,
`ingest economic` for the providers routed to those capabilities.

For SEC EDGAR: `trading ingest filings --symbols AAPL` then `trading ai filings list
--symbol AAPL`, and compare a few accession numbers and acceptance times with the
company's filing index on sec.gov.

## Network access from Claude Code cloud sessions

The development sessions that built this code ran with a network policy that blocks
these hosts: `data.alpaca.markets`, `paper-api.alpaca.markets`, `api.polygon.io`,
`finnhub.io`, `www.alphavantage.co`, `www.sec.gov`, `data.sec.gov`. To verify providers from such a session, add
those hosts to the environment's allowed domains (or save the API key for the host
through the session, which also allows it). Running the system anywhere else (your
machine, a server, Docker) needs no special configuration.
