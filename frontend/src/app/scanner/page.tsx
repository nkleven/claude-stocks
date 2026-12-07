"use client";

import Link from "next/link";
import { useState } from "react";
import { ScannerChart } from "@/components/ScannerChart";
import { useSession } from "@/components/Shell";
import { Badge, DataTable, Loading, Panel, StatusBadge, Tile } from "@/components/ui";
import { canTrade, post } from "@/lib/api";
import { dateTime, money, num, pct, sessionDate } from "@/lib/format";
import type { CandidateDetail, Evaluation, ScanCandidate, ScannerStatus, ScanRun } from "@/lib/scanner";
import { useApi } from "@/lib/useApi";

const ROOT = "/api/v1/scanner";
const PAGE_SIZE = 20;
const json = (value: unknown) => JSON.stringify(value ?? null, null, 2);
const words = (value: unknown) => typeof value === "string" ? value.replaceAll("_", " ") : json(value);

function JsonDetails({ title, value }: { title: string; value: unknown }) {
  return <details><summary>{title}</summary><pre style={{ whiteSpace: "pre-wrap", overflowWrap: "anywhere" }}>{json(value)}</pre></details>;
}

function Candidate({ symbol, runId, close }: { symbol: string; runId: number; close: () => void }) {
  const detail = useApi<CandidateDetail>(`${ROOT}/candidates/${encodeURIComponent(symbol)}?run_id=${runId}`);
  const c = detail.data;
  return (
    <Panel title={`${symbol} detail - run #${runId}`} actions={<button onClick={close}>Close detail</button>}>
      <Loading loading={detail.loading} error={detail.error} />
      {detail.error && <p className="note">Candidate detail unavailable for this run. No current-run data has been substituted.</p>}
      {c && !detail.error && (
        <div className="stack">
          <p><strong>{c.name ?? c.symbol}</strong> <StatusBadge status={c.status} /> {c.reason}</p>
          <p className="note">Daily bar: {dateTime(c.bar_ts)}. Forecasts are estimates, not realized returns or guaranteed probabilities.</p>
          <ScannerChart bars={c.chart} />
          <div className="grid tiles">
            <Tile label="Price" value={money(c.price)} />
            <Tile label="Expected return (5 sessions)" value={pct(c.expected_return)} />
            <Tile label="Probability up (5 sessions)" value={pct(c.probability_up)} />
            <Tile label="Entry / stop / target" value={`${money(c.entry)} / ${money(c.stop)} / ${money(c.target)}`} />
          </div>
          <h3>Score explanation</h3>
          <p>Score {num(c.score, 2)} is a ranking signal, not accuracy or a probability of profit.</p>
          <DataTable rows={Object.entries(c.scoring ?? {})} rowKey={([category]) => category} empty="Score breakdown unavailable." columns={[
            { key: "category", label: "Category", render: ([category]) => words(category) },
            { key: "points", label: "Points / maximum", render: ([, s]) => `${num(s.points, 2)} / ${num(s.maximum, 2)}` },
            { key: "fraction", label: "Fraction", render: ([, s]) => pct(s.fraction) },
          ]} />
          <h3>Hypothetical risk sizing</h3>
          <p className="note">Assumes an empty reference account, not your brokerage balance or portfolio. This is analysis only; execution is not approved.</p>
          {c.risk ? <>
            <p>Basis: {words(c.risk.basis ?? "unavailable")}. Reference equity: {money(c.risk.reference_equity)}.
              {" "}Risk eligible: {c.risk.eligible === undefined ? "unknown" : c.risk.eligible ? "yes (review only)" : "no"}.
              {" "}Shares: {num(c.risk.shares)}. Position value: {money(c.risk.position_value)}.
              {" "}Dollar risk: {money(c.risk.dollar_risk)} ({pct(c.risk.risk_pct)}).
              {" "}Binding limit: {words(c.risk.binding_limit ?? "unavailable")}.</p>
            <p>Reasons: {c.risk.reasons?.join("; ") || "none supplied"}</p>
            <p>Warnings: {c.risk.warnings?.join("; ") || "none supplied"}</p>
            <JsonDetails title="Risk checks, targets and sizing limits" value={c.risk} />
          </> : <p className="muted">Risk sizing unavailable.</p>}
          <h3>Earnings and events</h3>
          <p>Next report: {sessionDate(c.earnings?.next_report_date, { year: true })}.
            {" "}Sessions until report: {num(c.earnings?.sessions_until)}.
            {" "}Coverage: {c.earnings?.coverage == null ? "unknown - absence of events is not proof of no earnings risk" : words(c.earnings.coverage)}.</p>
          <JsonDetails title="Reported events" value={c.earnings?.events ?? []} />
          <h3>Signals</h3>
          <DataTable rows={c.signals ?? []} rowKey={(s) => `${s.strategy}:${s.version}`} empty="No strategy signals supplied." columns={[
            { key: "strategy", label: "Strategy / version", render: (s) => `${s.strategy} ${s.version ?? ""}` },
            { key: "action", label: "Action (analysis)", render: (s) => s.action ?? "unavailable" },
            { key: "qualified", label: "Qualified", render: (s) => s.qualified === undefined ? "unknown" : s.qualified ? "yes" : "no" },
            { key: "reason", label: "Reason", wrap: true, render: (s) => s.reason ?? "unavailable" },
            { key: "checks", label: "Quality checks", wrap: true, render: (s) => json(s.quality_checks) },
          ]} />
          <h3>Forecast horizons</h3>
          <DataTable rows={c.forecast?.horizons ?? []} rowKey={(h) => h.horizon} empty="Forecast models unavailable; no forecasts supplied." columns={[
            { key: "horizon", label: "Sessions", render: (h) => h.horizon },
            { key: "expected", label: "Expected return", render: (h) => pct(h.expected_return) },
            { key: "up", label: "Probability up", render: (h) => pct(h.probability_up) },
            { key: "volatility", label: "Expected volatility", render: (h) => pct(h.expected_volatility) },
            { key: "adverse", label: "Adverse probability", render: (h) => pct(h.probability_adverse) },
            { key: "complete", label: "Coverage / missing", render: (h) => `${h.complete === true ? "complete" : "incomplete / unknown"}; ${json(h.missing)}` },
            { key: "models", label: "Model IDs", render: (h) => json(h.model_ids) },
          ]} />
          <h3>Rule-based analysis / AI narrative</h3>
          <p>{c.analysis?.summary ?? "Rule-based summary unavailable."}</p>
          <p className="note">{c.analysis?.ai_summary_status === "available" && c.analysis.ai_summary
            ? c.analysis.ai_summary
            : "AI summary unavailable: no validated narrative model. The explanation above is rule-based, not generated AI advice."}</p>
          {(c.analysis?.limitations ?? []).map((limitation, i) => <p className="note" key={i}>{limitation}</p>)}
          <p>Flags: {c.flags?.join("; ") || "none supplied"}</p>
          <JsonDetails title="Indicators and liquidity" value={{ indicators: c.indicators, liquidity: c.liquidity }} />
          <JsonDetails title="Forecast features" value={c.forecast?.features} />
          <h3>Ranking movements</h3>
          <p className="note">Historical ranks are not returns, resolved outcomes, or evidence of predictive accuracy. Compare ranks within their own universe and run.</p>
          <DataTable rows={(c.history ?? []).map((h, i, history) => ({ ...h, previousRank: history[i + 1]?.rank }))} rowKey={(h) => `${h.run_id}:${h.session_date ?? h.as_of}`} empty="No ranking history available." columns={[
            { key: "run", label: "Run", render: (h) => h.run_id ?? "unavailable" },
            { key: "session", label: "Session / as of", render: (h) => h.session_date ? sessionDate(h.session_date, { year: true }) : dateTime(h.as_of) },
            { key: "rank", label: "Rank", render: (h) => num(h.rank) },
            { key: "change", label: "Rank change", render: (h) => h.rank == null || h.previousRank == null ? "Unavailable" : h.previousRank > h.rank ? `Improved ${h.previousRank - h.rank}` : h.previousRank < h.rank ? `Declined ${h.rank - h.previousRank}` : "Unchanged" },
            { key: "score", label: "Score", render: (h) => num(h.score, 2) },
            { key: "status", label: "Status", render: (h) => h.status ?? "unavailable" },
          ]} />
        </div>
      )}
    </Panel>
  );
}

function Evaluations({ runId }: { runId: number }) {
  const [offset, setOffset] = useState(0);
  const [status, setStatus] = useState("");
  return <Panel title="Universe evaluations and exclusions">
    <div className="row">
      <div><label htmlFor="evaluation-status">Evaluation status filter</label>
        <input id="evaluation-status" value={status} placeholder="e.g. ineligible" onChange={(e) => { setStatus(e.target.value); setOffset(0); }} /></div>
    </div>
    <EvaluationRows key={`${runId}:${offset}:${status}`} runId={runId} offset={offset} status={status} setOffset={setOffset} />
  </Panel>;
}

function EvaluationRows({ runId, offset, status, setOffset }: {
  runId: number; offset: number; status: string; setOffset: (offset: number) => void;
}) {
  const query = new URLSearchParams({ limit: String(PAGE_SIZE), offset: String(offset) });
  if (status) query.set("status", status);
  const result = useApi<{ items: Evaluation[]; total: number }>(`${ROOT}/runs/${runId}/evaluations?${query}`);
  return <>
    <Loading loading={result.loading} error={result.error} />
    <DataTable rows={result.data?.items} rowKey={(r) => r.symbol} empty="No evaluations match this filter." columns={[
      { key: "symbol", label: "Symbol", render: (r) => r.symbol },
      { key: "status", label: "Status", render: (r) => <StatusBadge status={r.status} /> },
      { key: "reasons", label: "Reasons", wrap: true, render: (r) => r.reasons?.join("; ") || "none supplied" },
      { key: "flags", label: "Flags", wrap: true, render: (r) => r.flags?.join("; ") || "none supplied" },
      { key: "metrics", label: "Evidence", render: (r) => <JsonDetails title={`${r.symbol} metrics and signals`} value={{ metrics: r.metrics, signals: r.signals }} /> },
    ]} />
    <div className="row">
      <button disabled={offset === 0 || result.loading} onClick={() => setOffset(Math.max(0, offset - PAGE_SIZE))}>Previous evaluations</button>
      <span className="small">{result.data ? `${offset + (result.data.total ? 1 : 0)}-${offset + result.data.items.length} of ${result.data.total}` : "Total unavailable"}</span>
      <button disabled={!result.data || offset + PAGE_SIZE >= result.data.total || result.loading} onClick={() => setOffset(offset + PAGE_SIZE)}>Next evaluations</button>
    </div>
  </>;
}

type SortKey = "rank" | "symbol" | "score" | "price" | "expected_return" | "probability_up" | "relative_strength" | "volume_ratio" | "risk_reward";

function RunView({ selection }: { selection: string }) {
  const result = useApi<ScanRun>(selection === "latest" ? `${ROOT}/latest` : `${ROOT}/runs/${encodeURIComponent(selection)}`);
  const [search, setSearch] = useState("");
  const [strategy, setStrategy] = useState("");
  const [minScore, setMinScore] = useState("");
  const [sort, setSort] = useState<SortKey>("rank");
  const [direction, setDirection] = useState("asc");
  const [symbol, setSymbol] = useState<string>();
  const run = result.data;
  const candidates = run?.candidates ?? [];
  const rows = candidates.filter((c) =>
    `${c.symbol} ${c.name ?? ""}`.toLowerCase().includes(search.trim().toLowerCase())
    && (!strategy || c.strategy === strategy)
    && (minScore === "" || (c.score != null && c.score >= Number(minScore))),
  ).sort((a, b) => {
    const av = a[sort], bv = b[sort];
    if (av == null) return bv == null ? 0 : 1;
    if (bv == null) return -1;
    const order = typeof av === "string" && typeof bv === "string" ? av.localeCompare(bv) : Number(av) - Number(bv);
    return direction === "asc" ? order : -order;
  });
  return <>
    <Panel title={selection === "latest" ? "Latest scan" : `Historical scan #${selection}`} actions={<button onClick={result.reload}>Refresh scan</button>}>
      <Loading loading={result.loading} error={result.error} />
      {result.error && <p className="note">Scan unavailable. A 404 means no stored scan exists for this selection; no sample data is shown.</p>}
      {!result.loading && !result.error && !run && <p className="muted">No completed scan available.</p>}
      {run && !result.error && <>
        <div className="row">
          <strong>Run #{run.id}</strong><StatusBadge status={run.status} />
          <Badge tone={run.synthetic_data ? "warning" : "neutral"}>{run.synthetic_data ? "SYNTHETIC - not market results" : "Historical daily analysis - not live"}</Badge>
          <span>Session: {sessionDate(run.session_date, { year: true })}</span>
        </div>
        {run.status === "partial" && <p role="alert" className="note">Partial scan: coverage is incomplete. Candidates and ranks may omit parts of the universe.</p>}
        {run.status === "running" && <p role="status">Scan is running; results are not final. Refresh to check completion.</p>}
        {run.status === "failed" && <p role="alert" className="error">Scan failed. Any displayed rows are incomplete and must not be treated as a successful ranking.</p>}
        {run.error && <p role="alert" className="error">{run.error}</p>}
        <div className="grid tiles" style={{ marginTop: 12 }}>
          <Tile label="Universe" value={num(run.universe_size)} sub={run.audit?.universe?.scope ?? "Scope unavailable"} />
          <Tile label="Eligible" value={num(run.eligible_count)} />
          <Tile label="Candidates" value={num(run.candidate_count ?? run.candidates?.length)} />
          <Tile label="Duration" value={run.duration_seconds == null ? "Unavailable" : `${num(run.duration_seconds, 2)}s`} />
        </div>
        <p>As of: {dateTime(run.as_of)}. Created: {dateTime(run.created_at)}. Finished: {dateTime(run.finished_at)}.</p>
        <p>Data kind: {run.audit?.data_kind ?? "unknown"}.
          {" "}Freshness: {run.audit?.data_freshness == null ? "unknown" : words(run.audit.data_freshness)}.
          {" "}Data timestamp: {dateTime(run.audit?.data_timestamp)}.
          {" "}Universe complete: {run.audit?.universe?.complete === undefined ? "unknown" : run.audit.universe.complete ? "yes" : "no"}.</p>
        {(run.audit?.universe?.warnings ?? []).map((warning, i) => <p className="note" key={i}>{warning}</p>)}
        <p>Regime at scan: {words(run.regime ?? "unknown")}</p>
        <p>Exclusions: {Object.entries(run.exclusions ?? {}).map(([reason, count]) => `${words(reason)}: ${count}`).join("; ") || "none reported"}</p>
        <JsonDetails title="Scan audit: statistics, errors, model versions and regime snapshot" value={run.audit} />
        <div className="row" style={{ marginTop: 16 }}>
          <div><label htmlFor="candidate-search">Symbol or company</label><input id="candidate-search" value={search} onChange={(e) => setSearch(e.target.value)} /></div>
          <div><label htmlFor="strategy-filter">Strategy filter</label><select id="strategy-filter" value={strategy} onChange={(e) => setStrategy(e.target.value)}>
            <option value="">All strategies</option>{[...new Set(candidates.map((c) => c.strategy).filter((s): s is string => !!s))].sort().map((s) => <option key={s}>{s}</option>)}
          </select></div>
          <div><label htmlFor="minimum-score">Minimum score</label><input id="minimum-score" type="number" step="any" value={minScore} onChange={(e) => setMinScore(e.target.value)} /></div>
          <div><label htmlFor="sort-by">Sort by</label><select id="sort-by" value={sort} onChange={(e) => setSort(e.target.value as SortKey)}>
            {(["rank", "symbol", "score", "price", "expected_return", "probability_up", "relative_strength", "volume_ratio", "risk_reward"] as const).map((key) => <option key={key} value={key}>{words(key)}</option>)}
          </select></div>
          <div><label htmlFor="sort-direction">Direction</label><select id="sort-direction" value={direction} onChange={(e) => setDirection(e.target.value)}>
            <option value="asc">Ascending</option><option value="desc">Descending</option>
          </select></div>
        </div>
        <DataTable rows={rows} rowKey={(c) => c.symbol} empty={candidates.length ? "No candidates match these filters." : "No candidates in this scan."} columns={[
          { key: "rank", label: "Rank", num: true, render: (c: ScanCandidate) => c.rank },
          { key: "symbol", label: "Symbol", render: (c) => <button onClick={() => setSymbol(c.symbol)} aria-expanded={symbol === c.symbol}>{c.symbol}</button> },
          { key: "name", label: "Company", render: (c) => c.name ?? "Unavailable" },
          { key: "price", label: "Price", num: true, render: (c) => money(c.price) },
          { key: "score", label: "Score", num: true, render: (c) => num(c.score, 2) },
          { key: "strategy", label: "Strategy", render: (c) => c.strategy ?? "Unavailable" },
          { key: "rs", label: "Relative strength", num: true, render: (c) => num(c.relative_strength, 3) },
          { key: "rsi", label: "RSI 14", num: true, render: (c) => num(c.indicators?.rsi_14, 1) },
          { key: "adx", label: "ADX 14", num: true, render: (c) => num(c.indicators?.adx_14, 1) },
          { key: "volume", label: "Volume ratio", num: true, render: (c) => num(c.volume_ratio, 2) },
          { key: "expected", label: "Expected return (5 sessions)", num: true, render: (c) => pct(c.expected_return) },
          { key: "up", label: "Probability up (5 sessions)", num: true, render: (c) => pct(c.probability_up) },
          { key: "entry", label: "Entry", num: true, render: (c) => money(c.entry) },
          { key: "stop", label: "Stop", num: true, render: (c) => money(c.stop) },
          { key: "target", label: "Target", num: true, render: (c) => money(c.target) },
          { key: "rr", label: "Reward / risk", num: true, render: (c) => num(c.risk_reward, 2) },
          { key: "shares", label: "Suggested shares", num: true, render: (c) => num(c.risk?.shares) },
          { key: "value", label: "Position value", num: true, render: (c) => money(c.risk?.position_value) },
          { key: "risk", label: "Dollar risk", num: true, render: (c) => money(c.risk?.dollar_risk) },
          { key: "holding", label: "Holding sessions", num: true, render: (c) => num(c.holding_sessions) },
          { key: "bar", label: "Bar timestamp", render: (c) => dateTime(c.bar_ts) },
          { key: "earnings", label: "Next earnings / sessions", render: (c) => `${sessionDate(c.earnings?.next_report_date, { year: true })} / ${num(c.earnings?.sessions_until)}` },
          { key: "flags", label: "Flags", wrap: true, render: (c) => c.flags?.join("; ") || "none supplied" },
          { key: "reason", label: "Reason", wrap: true, render: (c) => c.reason ?? "Unavailable" },
          { key: "status", label: "Status", render: (c) => <StatusBadge status={c.status} /> },
        ]} />
      </>}
    </Panel>
    {run && !result.error && symbol && <Candidate key={`${run.id}:${symbol}`} symbol={symbol} runId={run.id} close={() => setSymbol(undefined)} />}
    {run && !result.error && <Evaluations key={run.id} runId={run.id} />}
  </>;
}

function History({ selected, select, revision }: { selected: string; select: (id: string) => void; revision: number }) {
  const [start, setStart] = useState("");
  const [end, setEnd] = useState("");
  const [status, setStatus] = useState("");
  const [offset, setOffset] = useState(0);
  const query = new URLSearchParams({ limit: String(PAGE_SIZE), offset: String(offset) });
  if (start) query.set("start", start);
  if (end) query.set("end", end);
  if (status) query.set("status", status);
  return <Panel title="Scan history">
    <div className="row">
      <div><label htmlFor="history-start">From session</label><input id="history-start" type="date" value={start} onChange={(e) => { setStart(e.target.value); setOffset(0); }} /></div>
      <div><label htmlFor="history-end">Through session</label><input id="history-end" type="date" value={end} onChange={(e) => { setEnd(e.target.value); setOffset(0); }} /></div>
      <div><label htmlFor="history-status">Run status</label><select id="history-status" value={status} onChange={(e) => { setStatus(e.target.value); setOffset(0); }}>
        <option value="">All statuses</option>{["running", "succeeded", "partial", "failed"].map((s) => <option key={s}>{s}</option>)}
      </select></div>
      <button onClick={() => select("latest")}>View latest scan</button>
    </div>
    {start && end && start > end ? <p role="alert">Start session must not be after end session.</p> :
      <HistoryRows key={`${query}:${revision}`} query={query.toString()} offset={offset} setOffset={setOffset} selected={selected} select={select} />}
  </Panel>;
}

function HistoryRows({ query, offset, setOffset, selected, select }: {
  query: string; offset: number; setOffset: (value: number) => void; selected: string; select: (id: string) => void;
}) {
  const history = useApi<{ items: ScanRun[] }>(`${ROOT}/history?${query}`);
  return <>
    <Loading loading={history.loading} error={history.error} />
    <DataTable rows={history.data?.items} rowKey={(run) => run.id} empty="No stored scans match this period." columns={[
      { key: "run", label: "Run", render: (run) => <button aria-pressed={selected === String(run.id)} onClick={() => select(String(run.id))}>View run #{run.id}</button> },
      { key: "session", label: "Session", render: (run) => sessionDate(run.session_date, { year: true }) },
      { key: "status", label: "Status", render: (run) => <StatusBadge status={run.status} /> },
      { key: "candidates", label: "Candidates", render: (run) => num(run.candidate_count) },
      { key: "data", label: "Data", render: (run) => run.synthetic_data ? "SYNTHETIC" : run.audit?.data_kind ?? "historical / provenance unknown" },
    ]} />
    <div className="row">
      <button disabled={offset === 0 || history.loading} onClick={() => setOffset(Math.max(0, offset - PAGE_SIZE))}>Previous runs</button>
      <span className="small">History page {offset / PAGE_SIZE + 1}</span>
      <button disabled={history.loading || (history.data?.items.length ?? 0) < PAGE_SIZE} onClick={() => setOffset(offset + PAGE_SIZE)}>Next runs</button>
    </div>
  </>;
}

interface Backtest {
  backtest_id: number; strategy: string; status: string; start_date: string; end_date: string;
  synthetic_data: boolean | null; metrics: Record<string, number | null> | null;
}

function Performance() {
  const backtests = useApi<Backtest[]>("/api/v1/backtests?limit=20");
  const performance = useApi<{
    model_accuracy: { status: string; observations: number; brier_score: number | null };
    strategy_performance: { status: string; reason: string };
  }>(`${ROOT}/performance`);
  return <Panel title="Performance and validation">
    <p className="note">Ranking movement, scores and forecast probabilities are not realized returns or accuracy. Scanner performance unavailable until outcomes resolve.</p>
    <Loading loading={performance.loading} error={performance.error} />
    {performance.data && <>
      <p>Model outcome monitoring: {words(performance.data.model_accuracy.status)}.
        {" "}Resolved calibrated predictions: {num(performance.data.model_accuracy.observations)}.
        {" "}Brier score: {num(performance.data.model_accuracy.brier_score, 4)} (lower is better; not a win rate).</p>
      <p>{performance.data.strategy_performance.reason}</p>
    </>}
    <p>Existing strategy backtests below are separate simulations, not validation of scanner selections. No scanner win rate or return is inferred from them.</p>
    <Loading loading={backtests.loading} error={backtests.error} />
    <DataTable rows={backtests.data} rowKey={(b) => b.backtest_id} empty="No backtest results available." columns={[
      { key: "run", label: "Backtest", render: (b) => `#${b.backtest_id} ${b.strategy}` },
      { key: "status", label: "Status", render: (b) => b.status },
      { key: "period", label: "Period", render: (b) => `${sessionDate(b.start_date, { year: true })} to ${sessionDate(b.end_date, { year: true })}` },
      { key: "data", label: "Data", render: (b) => b.synthetic_data ? "SYNTHETIC - not market results" : b.synthetic_data === false ? "Historical simulation" : "Unknown provenance" },
      { key: "return", label: "Simulated total return", render: (b) => pct(b.metrics?.total_return) },
      { key: "drawdown", label: "Simulated max drawdown", render: (b) => pct(b.metrics?.max_drawdown) },
      { key: "trades", label: "Simulated trades", render: (b) => num(b.metrics?.trades) },
    ]} />
    {backtests.error && <p className="note">Backtest validation unavailable. No performance numbers have been substituted.</p>}
    <p className="note">Backtests use estimated costs and simulated fills. Past or simulated results do not predict future returns. <Link href="/strategies">View strategy validation</Link>.</p>
  </Panel>;
}

export default function Scanner() {
  const session = useSession();
  const status = useApi<ScannerStatus>(`${ROOT}/status`, 60_000);
  const regime = useApi<{
    regime: string; reasons?: string[];
    details?: {
      index_trend?: Record<string, number | null>;
      vix?: number | null;
      breadth?: { pct_above_50?: number | null; measured?: number };
    };
  }>(`${ROOT}/market-regime`);
  const config = useApi<Record<string, unknown>>(`${ROOT}/config`);
  const [selection, setSelection] = useState("latest");
  const [revision, setRevision] = useState(0);
  const [busy, setBusy] = useState(false);
  const [rerun, setRerun] = useState(false);
  const [runError, setRunError] = useState<string>();
  const [notice, setNotice] = useState<string>();

  async function runScan() {
    if (busy || !canTrade(session?.role)) return;
    setBusy(true);
    setRunError(undefined);
    setNotice(undefined);
    try {
      const run = await post<ScanRun>(`${ROOT}/run?rerun=${rerun}`);
      setSelection(String(run.id));
      setNotice(`Scan #${run.id}: ${run.status}. No orders were placed.`);
      setRevision((value) => value + 1);
      status.reload();
    } catch (error) {
      setRunError(error instanceof Error ? error.message : "Scan request failed");
    } finally {
      setBusy(false);
    }
  }

  return <div className="stack">
    <div className="page-head"><h1>DAILY MARKET SCANNER</h1></div>
    <p className="note">Analysis only. Daily historical / delayed data, not live brokerage quotes, paper execution, or trade recommendations. Execution is disabled. Forecasts are estimates; no order controls are available.</p>
    <Panel title="Scanner status" actions={<button onClick={status.reload}>Refresh status</button>}>
      <Loading loading={status.loading && !status.data} error={status.error} />
      <div className="grid tiles">
        <Tile label="Market" value={words(status.data?.market_status ?? "unknown")} />
        <Tile label="Last completed session" value={sessionDate(status.data?.last_completed_session, { year: true })} />
        <Tile label="Last successful scan" value={status.data?.last_successful_scan ? `#${status.data.last_successful_scan.id}` : "None available"} sub={dateTime(status.data?.last_successful_scan?.finished_at)} />
        <Tile label="Last attempt" value={status.data?.last_run ? `#${status.data.last_run.id} ${status.data.last_run.status}` : "None available"} />
        <Tile label="Current data freshness" value={words(status.data?.data_freshness ?? "unavailable")} />
      </div>
      {status.data && (status.data.execution_enabled !== false || status.data.analysis_only !== true) && <p role="alert" className="error">Unexpected scanner safety status. This dashboard does not enable execution.</p>}
      <p>Current market regime: {regime.data?.regime ?? "unknown"}</p>
      <div className="grid tiles">
        {["SPY", "QQQ", "IWM"].map((symbol) => {
          const trend = regime.data?.details?.index_trend?.[symbol];
          return <Tile key={symbol} label={`${symbol} trend`} value={trend == null ? "Unavailable" : trend > 0 ? "Positive" : trend < 0 ? "Negative" : "Neutral"} sub={trend == null ? undefined : `Trend score ${num(trend, 2)} (-1 to 1)`} />;
        })}
        <Tile label="VIX daily close" value={regime.data?.details?.vix == null ? "Unavailable" : num(regime.data.details.vix, 2)} />
        <Tile label="Breadth above SMA50" value={pct(regime.data?.details?.breadth?.pct_above_50)} sub={`Configured universe sample: ${num(regime.data?.details?.breadth?.measured)} stocks; not exchange-wide breadth`} />
      </div>
      <Loading loading={regime.loading} error={regime.error} />
      <p className="note">{regime.data?.reasons?.join("; ") || "No regime explanation available."} Current regime may differ from a historical scan snapshot.</p>
      <JsonDetails title="Current regime evidence" value={regime.data?.details} />
      {canTrade(session?.role) ? <div className="row">
        <label><input type="checkbox" checked={rerun} disabled={busy} onChange={(e) => setRerun(e.target.checked)} /> Recompute existing daily session</label>
        <button className="primary" disabled={busy} onClick={runScan}>{busy ? "Running scan..." : "Run daily analysis"}</button>
      </div> : <p className="note">Manual scans require the trader or admin role. Viewing analysis does not authorize trading.</p>}
      {runError && <p role="alert" className="error">{runError}</p>}
      {notice && <p role="status">{notice}</p>}
    </Panel>
    <History selected={selection} select={setSelection} revision={revision} />
    <RunView key={`${selection}:${revision}`} selection={selection} />
    <Performance />
    <Panel title="Scanner configuration (read only)">
      <Loading loading={config.loading} error={config.error} />
      {config.data && <pre style={{ whiteSpace: "pre-wrap", overflowWrap: "anywhere" }}>{json(config.data)}</pre>}
      <p className="note">Reference equity and limits are hypothetical analysis settings, not account buying power. This page cannot change configuration or submit orders.</p>
    </Panel>
  </div>;
}
