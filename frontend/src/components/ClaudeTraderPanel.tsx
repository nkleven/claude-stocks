"use client";

import { Badge, DataTable, Loading, Panel } from "@/components/ui";
import { money, pct } from "@/lib/format";
import { useApi } from "@/lib/useApi";

export interface ClaudeDecision {
  symbol: string;
  action: "BUY" | "SELL" | "HOLD";
  entry: number | null;
  stop: number | null;
  target: number | null;
  confidence: number;
  horizon_sessions: number;
  reason: string;
  key_risks: string[];
}
interface ClaudeCall {
  id: number;
  created_at: string;
  for_session: string;
  status: string;
  reason: string | null;
  api_called: boolean;
  model_used: string | null;
  cost_usd: number;
  actionable: number;
  dropped: number;
  decisions?: ClaudeDecision[];
  dropped_decisions?: { symbol: string | null; action: string | null; why: string }[];
}
export interface ClaudeTraderSummary {
  enabled: boolean;
  mode: string;
  key_configured: boolean;
  model: string;
  effort: string;
  cost: { month_to_date_usd: number; monthly_budget_usd: number; remaining_usd: number; budget_exhausted: boolean; estimate_note: string };
  latest: ClaudeCall | null;
  recent_calls: ClaudeCall[];
  results: { trades: number; open: number; closed: number; wins: number; losses: number; win_rate: number | null; realized_pnl: number };
  disclaimer: string;
}

const tone = { BUY: "good", SELL: "warning", HOLD: "neutral" } as const;

export function ClaudeTraderView({ data }: { data: ClaudeTraderSummary }) {
  const { cost, results, latest } = data;
  const actionable = (latest?.decisions ?? []).filter((d) => d.action !== "HOLD");
  return <div className="stack">
    <p>
      Status: <strong>{data.enabled ? "enabled" : "off"}</strong>{" · "}
      API key: <strong>{data.key_configured ? "configured" : "not configured"}</strong>{" · "}
      Model: <strong>{data.model}</strong> ({data.effort} effort){" · "}
      Mode: <strong>{data.mode}</strong>
    </p>
    {data.mode !== "paper" && <p className="error" role="alert">Not paper mode: the Claude trader refuses to run and holds every symbol.</p>}
    <div className="grid tiles">
      <div className="tile"><div className="label">Spent this month</div><div className="value">{money(cost.month_to_date_usd)}</div><div className="sub">of {money(cost.monthly_budget_usd)} budget{cost.budget_exhausted ? " (reached: no more calls this month)" : ""}</div></div>
      <div className="tile"><div className="label">Closed trades</div><div className="value">{results.wins} won / {results.losses} lost</div><div className="sub">{results.win_rate == null ? "no closed trades yet" : `win rate ${pct(results.win_rate, 0)}`} · {results.open} open</div></div>
      <div className="tile"><div className="label">Realized P&amp;L</div><div className="value">{money(results.realized_pnl)}</div><div className="sub">paper, after fills</div></div>
    </div>
    <h3>Latest decisions{latest ? ` for ${latest.for_session}` : ""}</h3>
    {!latest && <p className="muted">No decisions yet. Once enabled with a key, Claude decides after each close for the next session.</p>}
    {latest?.reason && <p><strong>Market view:</strong> {latest.reason}</p>}
    {latest && <DataTable rows={actionable} rowKey={(d) => d.symbol} empty="Claude held every symbol." columns={[
      { key: "s", label: "Symbol", render: (d) => <strong>{d.symbol}</strong> },
      { key: "a", label: "Action", render: (d) => <Badge tone={tone[d.action]}>{d.action}</Badge> },
      { key: "l", label: "Entry / stop / target", render: (d) => d.action === "BUY" ? `${money(d.entry)} / ${money(d.stop)} / ${money(d.target)}` : "—" },
      { key: "c", label: "Confidence", num: true, render: (d) => pct(d.confidence, 0) },
      { key: "r", label: "Reason", wrap: true, render: (d) => d.reason },
      { key: "k", label: "Key risks", wrap: true, render: (d) => d.key_risks.join("; ") || "—" },
    ]} />}
    {latest && (latest.dropped_decisions?.length ?? 0) > 0 && <details>
      <summary>{latest.dropped_decisions!.length} decisions dropped by validation</summary>
      <ul>{latest.dropped_decisions!.map((d, i) => <li key={i}><strong>{d.symbol ?? "?"}</strong> {d.action ?? ""}: {d.why}</li>)}</ul>
    </details>}
    <h3>Recent decision steps</h3>
    <DataTable rows={data.recent_calls} rowKey={(c) => c.id} empty="No decision steps recorded." columns={[
      { key: "f", label: "For session", render: (c) => c.for_session },
      { key: "st", label: "Status", render: (c) => <Badge tone={c.status === "ok" ? "good" : "warning"}>{c.status.replaceAll("_", " ")}</Badge> },
      { key: "a", label: "Trades proposed", num: true, render: (c) => c.actionable },
      { key: "d", label: "Dropped", num: true, render: (c) => c.dropped },
      { key: "m", label: "Model", render: (c) => c.model_used ?? "—" },
      { key: "$", label: "Cost", num: true, render: (c) => money(c.cost_usd, 4) },
      { key: "w", label: "Note", wrap: true, render: (c) => c.status === "ok" ? "" : c.reason ?? "" },
    ]} />
    <p className="note">{data.disclaimer} {cost.estimate_note}</p>
  </div>;
}

export function ClaudeTraderPanel() {
  const state = useApi<ClaudeTraderSummary>("/api/v1/ai/claude-trader", 120_000);
  return <Panel title="Claude trader (paper only)">
    <Loading error={state.error} loading={state.loading && !state.data} />
    {state.data && <ClaudeTraderView data={state.data} />}
  </Panel>;
}
