"use client";

import { Term } from "@/components/Term";
import { RecordFacts, type Json } from "@/components/RecordFacts";
import { DataTable, Loading, Panel, StatusBadge, Tile } from "@/components/ui";
import { dateTime, num, pct } from "@/lib/format";
import { useApi } from "@/lib/useApi";

interface Validation {
  evaluated_at: string; verdict: string;
  criteria: { name: string; status: string; observed: Json; required: Json; note: string }[];
  results: { paper: { calendar_days: number; closed_trades: number; expectancy_after_costs: number | null }; simulated: { closed_trades: number } };
}
const LABELS: Record<string, string> = {
  calendar_days: "Time gathering paper evidence", closed_trades: "Closed paper trades",
  expectancy_after_costs: "Average trade after modeled costs", max_drawdown: "Peak-to-trough drawdown",
  no_unresolved_critical_issues: "No unresolved critical reconciliation issues",
  reconciliation_success: "Reconciliation completion rate", complete_audit_records: "Complete decision and order records",
  stable_operation: "Worker job failure rate",
};
export default function ValidationPage() {
  const q = useApi<Validation>("/api/v1/trading/validation", 60_000);
  const d = q.data;
  return <div className="stack">
    <div className="page-head"><h1><Term name="paper-validation" /></h1><span className="muted">Evaluated {dateTime(d?.evaluated_at)}</span></div>
    <p className="note">Criteria met does not mean profitable. This program measures minimum evidence and stable controls; it never changes the trading mode. Backtests and local simulator fills never count as Alpaca paper-account evidence.</p>
    <Loading error={q.error} loading={q.loading && !d} />
    {d && <>
      <div className="grid tiles"><Tile label="Current verdict" value={<StatusBadge status={d.verdict} />} />
        <Tile label="Paper calendar days" value={num(d.results.paper.calendar_days)} />
        <Tile label="Closed paper trades" value={num(d.results.paper.closed_trades)} />
        <Tile label="Separate simulator practice" value={`${num(d.results.simulated.closed_trades)} closed trades`} sub="Excluded from the program" />
      </div>
      <Panel title="Every criterion"><DataTable rows={d.criteria} rowKey={(row) => row.name} columns={[
        { key: "name", label: "Criterion", wrap: true, render: (row) => LABELS[row.name] ?? row.name.replaceAll("_", " ") },
        { key: "status", label: "Progress", render: (row) => <StatusBadge status={row.status} /> },
        { key: "observed", label: "Observed", wrap: true, render: (row) => ["max_drawdown", "reconciliation_success", "stable_operation"].includes(row.name) && typeof row.observed === "number" ? pct(row.observed) : <RecordFacts value={row.observed} name={row.name} /> },
        { key: "required", label: "Required", wrap: true, render: (row) => ["max_drawdown", "reconciliation_success", "stable_operation"].includes(row.name) && typeof row.required === "number" ? pct(row.required) : <RecordFacts value={row.required} name={row.name} /> },
        { key: "note", label: "Meaning", wrap: true, render: (row) => row.note || "Measured from the active broker paper run, not practice." },
      ]} /></Panel>
    </>}
  </div>;
}
