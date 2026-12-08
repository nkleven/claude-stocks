"use client";

import Link from "next/link";
import { useState } from "react";
import { RecordFacts, type Json } from "@/components/RecordFacts";
import { DataTable, Loading, Panel } from "@/components/ui";
import { downloadText } from "@/lib/export";
import { dateTime, money, sessionDate } from "@/lib/format";
import { useApi } from "@/lib/useApi";
import type { Journal } from "@/lib/operator";

interface StoredReport { session_date: string; updated_at: string; realized_pnl: number | null; orders: number }
function Report({ path, name }: { path: string; name: string }) {
  const q = useApi<Record<string, Json>>(path, 60_000);
  const [evidence, setEvidence] = useState(false);
  const digest = q.data?.operator_digest;
  const lines = digest && typeof digest === "object" && !Array.isArray(digest) ? digest.lines : null;
  const text = Array.isArray(lines) ? [
    `Paper trading digest - ${name}`,
    ...lines.filter((line): line is string => typeof line === "string"),
    typeof q.data?.disclaimer === "string" ? q.data.disclaimer : "Paper results do not predict future returns or promise profit.",
  ].join("\n\n") : "";
  return <Panel title="Selected report" actions={<div className="row"><button disabled={!text || q.loading || !!q.error} onClick={() => downloadText(text, `${name}.txt`, "text/plain")}>Download digest</button><button disabled={!q.data || q.loading || !!q.error} onClick={() => {
    if (q.data) downloadText(JSON.stringify(q.data, null, 2), `${name}.json`, "application/json");
  }}>Download exact JSON</button></div>}>
    <Loading error={q.error} loading={q.loading && !q.data} />
    {Array.isArray(lines) && <section><h3>Operator digest</h3>{lines.filter((line): line is string => typeof line === "string").map((line, index) => <p key={index}>{line}</p>)}</section>}
    {q.data && <details onToggle={(event) => setEvidence(event.currentTarget.open)}><summary>Exact recorded evidence</summary>{evidence && <RecordFacts value={Object.fromEntries(Object.entries(q.data).filter(([key]) => key !== "disclaimer"))} />}</details>}
  </Panel>;
}
export default function ReportsPage() {
  const [period, setPeriod] = useState("daily");
  const [on, setOn] = useState("");
  const [run, setRun] = useState("");
  const runs = useApi<Pick<Journal, "runs" | "paper_run">>("/api/v1/operator/journal?limit=1");
  const stored = useApi<StoredReport[]>(`/api/v1/trading/reports?limit=100${run ? `&paper_run_id=${run}` : ""}`, 60_000);
  const day = on || stored.data?.[0]?.session_date;
  const params = new URLSearchParams();
  if (run) params.set("paper_run_id", run);
  const dailyQuery = params.size ? `?${params}` : "";
  if (on) params.set("on", on);
  const path = period === "daily" ? day && !stored.loading ? `/api/v1/trading/reports/${day}${dailyQuery}` : null :
    `/api/v1/trading/reports/period/${period}${params.size ? `?${params}` : ""}`;
  return <div className="stack">
    <div className="page-head"><div><h1>Reports</h1><p className="muted">Daily, weekly and monthly records for one explicitly selected account run.</p></div></div>
    <Panel title="Choose a report"><div className="row">
      <label>Period<select value={period} onChange={(event) => { setPeriod(event.target.value); setOn(""); }}><option value="daily">Daily</option><option value="weekly">Weekly</option><option value="monthly">Monthly</option></select></label>
      <label>{period === "daily" ? "Session date" : "Any date in the period"}<input type="date" value={on} onChange={(event) => setOn(event.target.value)} /></label>
      <label>Paper run<select value={run} onChange={(event) => { setRun(event.target.value); setOn(""); }}><option value="">Current run</option>{runs.data?.runs.map((item) => <option key={item.id} value={item.id}>{item.label}{item.ended_at ? " (archived)" : ""}</option>)}</select></label>
    </div><p className="note">Daily reports are stored after the scheduled report job. Weekly/monthly views summarize stored evidence; missing account history is never filled with invented returns.</p></Panel>
    <Loading error={stored.error ?? runs.error} loading={stored.loading} />
    {path ? <Report key={path} path={path} name={`trading-run-${run || runs.data?.paper_run?.id || "current"}-${period}-${on || day || "current"}`} /> : !stored.loading && <Panel><p>No daily reports in this run yet. The first appears after its scheduled post-close report job. <Link href="/">See the autopilot schedule</Link>.</p></Panel>}
    <Panel title="Recent stored daily reports"><DataTable rows={stored.loading ? undefined : stored.data} rowKey={(row) => row.session_date} empty="No stored daily reports yet; they appear after the report job completes." columns={[
      { key: "date", label: "Session", render: (row) => <button onClick={() => { setPeriod("daily"); setOn(row.session_date); }}>{sessionDate(row.session_date)}</button> },
      { key: "pnl", label: "Fill P&L", render: (row) => money(row.realized_pnl) },
      { key: "orders", label: "Orders", render: (row) => row.orders },
      { key: "updated", label: "Generated", render: (row) => dateTime(row.updated_at) },
    ]} /></Panel>
  </div>;
}
