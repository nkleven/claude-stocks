"use client";

import Link from "next/link";
import { DataTable, Loading, Panel, StatusBadge, Tile } from "@/components/ui";
import { dateTime, num, pct, sessionDate } from "@/lib/format";
import type { OperatorHealth } from "@/lib/operator";
import { useApi } from "@/lib/useApi";

export default function HealthPage() {
  const q = useApi<OperatorHealth>("/api/v1/operator/health", 30_000);
  const d = q.data;
  return <div className="stack">
    <div className="page-head"><div><h1>System health</h1><p className="muted">Unknown is not healthy. These checks never place orders.</p></div><Link href="/help#health">Recovery guide</Link></div>
    <Loading error={q.error} loading={q.loading && !d} />
    {d && <>
      <div className="grid tiles">
        <Tile label="Worker progress" value={<StatusBadge status={d.worker.status} />} sub={`Last report ${dateTime(d.worker.at)} · ${num(d.worker.seconds_since_progress)} seconds ago`} />
        <Tile label="Leader lock" value={d.worker.leader_lock} sub={`Shared cache: ${d.worker.cache_backend}`} />
        <Tile label="Worker broker circuit" value={d.worker.broker_circuit?.replaceAll("_", " ") ?? "Not reported"} sub="Not applicable to a local simulator; a closed circuit is not a fresh broker probe" />
        <Tile label="Clean reconciliations" value={pct(d.reconciliation.clean_rate)} sub={`Last ${d.reconciliation.sample} checks in this run`} />
        <Tile label="Database / cache" value={`${d.database} / ${d.cache}`} />
      </div>
      <p className="note">{d.worker.note}</p>
      <Panel title="Data provider circuits (last worker report)">
        <p className="note">These are the last leader&apos;s recorded circuits, not fresh network probes. Read them with the worker age and lease above.</p>
        {d.worker.providers === null ? <p>No worker provider report yet. This does not mean providers are healthy.</p> : <DataTable rows={d.worker.providers} rowKey={(row) => row.name} empty="The last worker reported no providers." columns={[
          { key: "name", label: "Provider", render: (row) => row.name },
          { key: "circuit", label: "Circuit", render: (row) => String(row.circuit ?? "Unknown") },
          { key: "failures", label: "Consecutive failures", render: (row) => String(row.consecutive_failures ?? "Unknown") },
          { key: "latency", label: "Data latency", render: (row) => String(row.latency ?? "Unknown") },
        ]} />}
      </Panel>
      <Panel title="Latest account reconciliation">
        <p><StatusBadge status={d.reconciliation.latest_status} /> {dateTime(d.reconciliation.latest_at)}</p>
        {d.reconciliation.latest_error && <p className="error">{d.reconciliation.latest_error}</p>}
        {!d.reconciliation.sample && <p>No account checks yet in this run. The worker reconciles on connection/start and each trading cycle.</p>}
        {d.reconciliation.discrepancies.length > 0 && <ul>{d.reconciliation.discrepancies.map((issue, index) => <li key={index}>{String(issue.severity ?? "unknown")}: {String(issue.symbol ?? "account")} - {String(issue.message ?? issue.kind ?? "Review the reconciliation record")}</li>)}</ul>}
        <Link href="/activity">Open reconciliation and worker records</Link>
      </Panel>
      <Panel title="Data provider circuits (API process)">
        <p className="note">{d.provider_note}</p>
        <DataTable rows={d.providers} rowKey={(row) => row.name} empty="No providers configured in this process. Add encrypted data keys in Connections; actual ingestion can still report subscription errors." columns={[
          { key: "name", label: "Provider", render: (row) => row.name },
          { key: "circuit", label: "Circuit", render: (row) => String(row.circuit ?? "Unknown") },
          { key: "failures", label: "Consecutive failures", render: (row) => String(row.consecutive_failures ?? "Unknown") },
          { key: "latency", label: "Data latency", render: (row) => String(row.latency ?? "Unknown") },
        ]} />
        <Link href="/connections">Review connections</Link>
      </Panel>
      <Panel title="Daily price freshness"><DataTable rows={d.freshness} rowKey={(row) => row.symbol} empty="Symbols appear after a trading universe or session watchlist is configured." columns={[
        { key: "symbol", label: "Symbol", render: (row) => row.symbol },
        { key: "status", label: "Freshness", render: (row) => <StatusBadge status={row.status} /> },
        { key: "latest", label: "Latest stored daily bar", render: (row) => dateTime(row.latest_bar) },
        { key: "expected", label: "Expected completed session", render: (row) => sessionDate(row.expected_session) },
      ]} /><p className="note">Freshness alone is not data quality. The trading cycle independently checks gaps, price quality and risk before every entry.</p></Panel>
      <Panel title="Recent failed or partial jobs"><DataTable rows={d.job_failures} rowKey={(row) => row.id} empty="No failed or partial jobs recorded in this run. This does not prove that a worker is alive; check its heartbeat above." columns={[
        { key: "job", label: "Job", render: (row) => row.kind.replaceAll("_", " ") },
        { key: "status", label: "Result", render: (row) => <StatusBadge status={row.status} /> },
        { key: "at", label: "Started", render: (row) => dateTime(row.at) },
        { key: "error", label: "What happened", wrap: true, render: (row) => row.error ?? "Partial completion. Read the worker record for individual results." },
      ]} /></Panel>
    </>}
  </div>;
}
