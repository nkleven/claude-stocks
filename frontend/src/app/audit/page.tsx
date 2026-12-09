"use client";

import { useState } from "react";
import { useSession } from "@/components/Shell";
import { DataTable, Loading, Panel } from "@/components/ui";
import { isAdmin } from "@/lib/api";
import { dateTime } from "@/lib/format";
import { useApi } from "@/lib/useApi";

interface AuditEvent { id: number; ts: string; actor: string; action: string; entity_type: string | null; entity_id: string | null; details: Record<string, unknown> }
function AuditLog() {
  const [filters, setFilters] = useState("");
  const q = useApi<AuditEvent[]>(`/api/v1/audit?limit=200${filters}`, 30_000);
  return <div className="stack">
    <div className="page-head"><h1>Audit log</h1><span className="muted">Read-only · newest 200 matches</span></div>
    <Panel title="Find decisions"><form className="row" onSubmit={(event) => {
      event.preventDefault(); const form = new FormData(event.currentTarget);
      const values = new URLSearchParams();
      for (const key of ["actor", "action"]) { const value = String(form.get(key) ?? "").trim(); if (value) values.set(key, value); }
      setFilters(values.size ? `&${values}` : "");
    }}>
      <label>Actor (exact username or system)<input name="actor" maxLength={64} /></label>
      <label>Action (exact event name)<input name="action" maxLength={64} placeholder="e.g. autopilot.state_changed" /></label>
      <button>Apply filters</button>
    </form></Panel>
    <Loading error={q.error} loading={q.loading && !q.data} />
    <Panel><DataTable rows={q.data} rowKey={(row) => row.id} empty="No matching audit events. Setup, state changes, settings and trading decisions populate this append-only history." columns={[
      { key: "time", label: "Time", render: (row) => dateTime(row.ts) },
      { key: "actor", label: "Actor", render: (row) => row.actor },
      { key: "action", label: "Action", render: (row) => row.action },
      { key: "entity", label: "Record", render: (row) => `${row.entity_type ?? "system"} ${row.entity_id ?? ""}` },
      { key: "reason", label: "Reason and recorded detail", wrap: true, render: (row) => <details><summary>{typeof row.details.reason === "string" ? row.details.reason : "Read event details"}</summary><pre>{JSON.stringify(row.details, null, 2)}</pre></details> },
    ]} /></Panel>
  </div>;
}
export default function AuditPage() {
  const session = useSession();
  return isAdmin(session?.role) ? <AuditLog /> : <Panel title="Administrator access"><p>The audit log is read-only and restricted to administrators. Your account cannot change or view its records.</p></Panel>;
}
