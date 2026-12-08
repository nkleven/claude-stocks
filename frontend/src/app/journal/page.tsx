"use client";

import Link from "next/link";
import { useEffect, useState } from "react";
import { DataTable, Loading, Panel, StatusBadge } from "@/components/ui";
import { csv, downloadText } from "@/lib/export";
import { dateTime, money } from "@/lib/format";
import type { Journal } from "@/lib/operator";
import { useApi } from "@/lib/useApi";
import { DecisionChain } from "./DecisionChain";

function Explain({ id, run, expanded }: { id: number; run: number; expanded: boolean }) {
  const [open, setOpen] = useState(expanded);
  useEffect(() => { if (expanded) setOpen(true); }, [expanded]);
  return <details open={open} onToggle={(event) => setOpen(event.currentTarget.open)}>
    <summary>Explain trade #{id}</summary>{open && <DecisionChain id={id} run={run} />}
  </details>;
}

export default function JournalPage() {
  const [query, setQuery] = useState("");
  const [offset, setOffset] = useState(0);
  const [expanded, setExpanded] = useState<number>();
  const q = useApi<Journal>(`/api/v1/operator/journal?limit=50&offset=${offset}${query}`, 30_000);
  useEffect(() => {
    const raw = new URLSearchParams(window.location.search).get("trade");
    if (raw && /^\d+$/.test(raw)) setExpanded(Number(raw));
  }, []);
  const data = q.data;
  return <div className="stack">
    <div className="page-head"><div><h1>Trade journal</h1><p className="muted">{data?.paper_run?.label ?? "Select a paper run"} · one account run at a time</p></div>
      <button disabled={!data?.trades.length || q.loading || !!q.error} onClick={() => {
        if (!data) return;
        const rows = [["paper_run", "trade_id", "symbol", "strategy", "status", "quantity", "entry", "entered", "exit", "exit_reason", "fill_pnl"],
          ...data.trades.map((t) => [data.paper_run?.label, t.id, t.symbol, t.strategy, t.status, t.qty, t.entry_price, t.entry_at, t.exit_price, t.exit_reason, t.realized_pnl])];
        downloadText(csv(rows), `paper-journal-${data.paper_run?.id ?? "none"}-page-${offset / 50 + 1}.csv`, "text/csv;charset=utf-8");
      }}>Export this page as CSV</button>
    </div>
    <Panel title="Find trades">
      <form className="row" onSubmit={(event) => {
        event.preventDefault(); const f = new FormData(event.currentTarget);
        const params = new URLSearchParams();
        for (const key of ["symbol", "strategy", "status", "start", "end", "paper_run_id"]) {
          const value = String(f.get(key) ?? "").trim(); if (value) params.set(key, value);
        }
        setOffset(0); setExpanded(undefined); setQuery(params.size ? `&${params}` : "");
      }}>
        <label>Symbol<input name="symbol" maxLength={16} placeholder="e.g. NVDA" /></label>
        <label>Strategy<input name="strategy" maxLength={64} placeholder="e.g. breakout" /></label>
        <label>Status<select name="status"><option value="">All trades</option><option value="closed">Closed</option><option value="open">Open</option></select></label>
        <label>Entered on or after<input type="date" name="start" /></label>
        <label>Entered on or before<input type="date" name="end" /></label>
        <label>Paper run<select name="paper_run_id"><option value="">Current run</option>{data?.runs.map((run) => <option key={run.id} value={run.id}>{run.label}{run.ended_at ? " (archived)" : ""}</option>)}</select></label>
        <button type="submit">Apply filters</button>
      </form>
    </Panel>
    <Loading error={q.error} loading={q.loading} />
    {!q.loading && !q.error && expanded && data?.paper_run && !data.trades.some((trade) => trade.id === expanded) &&
      <Panel title={`Linked trade #${expanded}`}><DecisionChain id={expanded} run={data.paper_run.id} /></Panel>}
    <Panel>
      {data && !data.trades.length && <p>No matching trades in this run. Trades appear after risk-approved entries fill; closed trades get their exit reason after reconciliation. <Link href="/">See the next scheduled cycle</Link>.</p>}
      <DataTable rows={data?.trades} rowKey={(row) => row.id} empty="" columns={[
        { key: "symbol", label: "Symbol", render: (row) => <strong>{row.symbol}</strong> },
        { key: "strategy", label: "Strategy", render: (row) => row.strategy?.replaceAll("_", " ") ?? "Not recorded" },
        { key: "status", label: "Status", render: (row) => <StatusBadge status={row.status} /> },
        { key: "entry", label: "Entry", render: (row) => `${money(row.entry_price)} · ${dateTime(row.entry_at)}` },
        { key: "exit", label: "Exit", render: (row) => row.status === "closed" ? `${money(row.exit_price)} · ${row.exit_reason?.replaceAll("_", " ") ?? "unknown reason"}` : "Still open" },
        { key: "pnl", label: "Fill P&L", num: true, render: (row) => money(row.realized_pnl) },
        { key: "why", label: "Why this trade", wrap: true, render: (row) => data?.paper_run ? <Explain id={row.id} run={data.paper_run.id} expanded={expanded === row.id} /> : "Run not attributed" },
      ]} />
      <div className="row"><button disabled={offset === 0 || q.loading} onClick={() => setOffset(Math.max(0, offset - 50))}>Previous page</button><span className="small">Page {offset / 50 + 1}</span><button disabled={!data?.has_more || q.loading} onClick={() => setOffset(offset + 50)}>Next page</button></div>
      <p className="note">{data?.note} CSV exports only this filtered page, with its run label. Fill P&L is before additional modeled costs.</p>
    </Panel>
  </div>;
}
