# Prompt: Claude as an autonomous paper trader

Paste everything below the line into Claude Code, opened at the root of this repository.

---

I want to try fully automated trading **on paper only**: Claude reads the market each
session and decides what to buy, sell and hold, with no human approving individual
trades. This is an experiment to compare against the existing rule-based strategies,
not a step toward live trading.

## Read first, then plan

Before writing code, read these and summarise how a signal becomes a paper order today:

- `README.md`, `docs/HOW_IT_WORKS.md` (sections 6 and 7), `docs/ARCHITECTURE.md`,
  `docs/STRATEGIES.md`, `docs/RISK_ENGINE.md`, `docs/EXECUTION.md`
- `backend/strategies/base.py` (the `Signal` model and strategy interface),
  `backend/strategies/registry.py`, `backend/strategies/library/pullback.py` as an example
- `backend/scanner/ranking.py`, `backend/scanner/service.py`
- `backend/execution/worker.py`, `backend/execution/autopilot.py`, `backend/execution/gateway.py`
- `backend/risk/engine.py`, `backend/risk/approval.py`
- `backend/ai/sentiment.py`, `backend/ai/service.py`
- `backend/core/config.py` (`TradingConfig`, `AIConfig`, `AutopilotConfig`),
  `backend/core/credentials.py`, `config/trading.yaml`
- `tests/unit/test_architecture.py`

Then show me a short plan (files to add or change, and where the new strategy plugs into
the worker's day) and wait for my OK before implementing.

## What to build

A new strategy, `claude_trader`, that uses the Claude API to propose trades. It plugs into
the existing pipeline **as a strategy**, so everything downstream (regime policy, risk
engine sizing and approval, order gateway, protective stops, journal, reports) is
unchanged and applies to it exactly as to every other strategy.

### Decision loop (once per trading session, in the worker's market-analysis job)

1. Build a compact, point-in-time context from data the app already stores. Nothing
   after `as_of` may leak in. Include:
   - account: equity, cash, buying power, open positions with entry, stop, unrealised P&L,
     days held
   - regime: current label and component scores
   - per candidate symbol (the scanner's top N plus every symbol currently held):
     recent daily bars summarised (returns over 5/20/60 days, distance from 50/200 SMA,
     ATR, RSI, volume vs average), scanner score breakdown, the existing strategies'
     signals, model forecast if a production model exists (with its calibration
     warning), and the last few news headlines with their sentiment
   - the risk limits from config (so Claude proposes sizes and stops that can pass)
   - Claude's own last 10 decisions and how they turned out (from the journal)
2. Call Claude once with that context and get back structured output (JSON schema via
   `output_config.format`). One decision per symbol:
   `{symbol, action: BUY|SELL|HOLD, entry, stop, target, confidence 0-1,
   horizon_sessions, reason (<= 400 chars), key_risks}`.
3. Validate every decision in code before it becomes a `Signal`: symbol in the universe,
   long only (no SELL unless we hold it), finite prices, `stop < entry < target`
   for BUY, stop distance within 0.5–4 ATR, at most `max_new_entries_per_day` BUYs.
   Drop anything invalid and log why. Never let a validation failure raise into the
   worker loop.
4. Emit standard `Signal` objects (confidence kind `UNCALIBRATED`). SELL on a held
   position means exit through the existing exit path. The risk engine still sizes and
   approves; Claude never sets quantity directly.

### Claude API usage

- Use the official `anthropic` Python SDK (add it to `pyproject.toml`). Model
  `claude-opus-5-5`, adaptive thinking (the default), `output_config.effort: "high"`,
  streaming with `get_final_message()`.
- Turn on server-side refusal fallbacks (`betas=["server-side-fallback-2026-07-01"]`,
  `fallbacks="default"`), and check `stop_reason` before reading the content: on
  `refusal` or `max_tokens`, treat the whole session as HOLD and log it.
- Put the static instructions (role, rules, output schema, risk limits) in a cached
  system prompt; put the day's context in the user message.
- System prompt content: you are managing a **paper** account; capital preservation
  first; HOLD is always acceptable; every BUY needs a stop; explain reasoning briefly;
  do not chase moves already more than 2 ATR extended; respect the regime.
- Read the API key from the existing credential vault (new credential name
  `anthropic_api_key`), entered on the Connections/setup page like other provider keys.
  Fall back to the `ANTHROPIC_API_KEY` environment variable. With no key, the strategy
  emits HOLD for everything with reason "Claude API key not configured".
- Timeout (90 s) and SDK retries; on any API error the session is HOLD, an event is
  emitted, and the worker carries on.
- Put the API client in a new module (for example `backend/llm/`) that, like
  `backend.ai`, imports nothing from `backend.risk`, `backend.brokerages` or
  `backend.execution`. Extend `tests/unit/test_architecture.py` to enforce that.

### Hard guardrails (do not weaken any of these)

- **Paper only.** The strategy refuses to run (HOLD with a clear reason, plus a warning
  event) unless the trading mode is paper. Add a test proving it emits no BUY/SELL in
  live mode.
- No change to the risk engine, risk limits, halts, kill switch, the live gate or any
  existing architecture test. All existing tests must still pass.
- Disabled by default in `config/trading.yaml` (`claude_trader.enabled: false`) with
  params: `model`, `effort`, `max_candidates` (20), `max_new_entries_per_day` (2),
  `max_calls_per_day` (3), `monthly_budget_usd` (25). Validate them in the config
  model; unknown keys rejected as elsewhere.
- Cost control: record `usage` from every response (input, output, cache read tokens)
  and estimated cost; stop calling for the rest of the month once the budget is hit.

### Audit and visibility

- Store every call: prompt hash, full context sent, raw response, parsed decisions,
  validation drops, tokens and cost, model actually used (`response.model`). Add an
  Alembic migration for the table.
- Journal entries for Claude's trades link to the decision record, so
  **Journal → decision chain** shows Claude's reason next to the risk engine's verdict.
- Tag its paper trades with strategy `claude_trader` so the existing per-strategy
  performance in Reports compares it with the rule-based strategies.
- On the AI analysis page, add a "Claude trader" panel: today's decisions with
  reasons, month-to-date cost vs budget, and a win/loss summary.

### Tests

- Unit tests with the Anthropic client mocked (use `respx` or a fake client): valid
  decisions become signals; invalid ones are dropped with reasons; refusal, timeout,
  malformed JSON, missing key and budget exhausted all yield HOLD; no look-ahead data
  in the context builder; live mode yields HOLD.
- An API test for the new panel endpoint.
- Do not call the real API in tests.

### Docs

Update `docs/HOW_IT_WORKS.md` section 7, `docs/STRATEGIES.md` and `docs/USER_GUIDE.md`
to say plainly what Claude now controls on paper, what it cannot touch, how to turn it
on and off, and what it costs. Keep the existing "no promise of profit" wording.

## Finish

Run `ruff check .` and the full `pytest` suite, and fix anything you broke. Commit on a
new branch and open a draft PR. In your summary, list what I need to do to switch it on
(add the key, enable in config, restart the worker) and anything you could not finish.
