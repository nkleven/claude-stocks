"use client";

import { DataTable, Loading, Panel, StatusBadge } from "@/components/ui";
import { dateTime, money, num, signedMoney } from "@/lib/format";
import type { Notification, Order, ReconciliationSummary, Trade, WorkerRun } from "@/lib/types";
import { useApi } from "@/lib/useApi";
import { useState } from "react";
import Link from "next/link";

const TABS = ["Trades", "Orders", "Reconciliations", "Notifications", "Worker runs"] as const;
type Tab = (typeof TABS)[number];

function Trades() {
  const q = useApi<Trade[]>("/api/v1/trading/trades?limit=200", 30_000);
  return (
    <>
      <Loading error={q.error} loading={q.loading && !q.data} />
      <DataTable rows={q.data} rowKey={(x) => x.id} empty="No trades yet. Risk-approved fills appear after a trading cycle; see Autopilot for the next scheduled cycle." columns={[
        { key: "id", label: "#", num: true, render: (x) => x.id },
        { key: "s", label: "Symbol", render: (x) => <strong>{x.symbol}</strong> },
        { key: "st", label: "Strategy", render: (x) => x.strategy ?? "—" },
        { key: "status", label: "Status", render: (x) => <StatusBadge status={x.status} /> },
        { key: "q", label: "Qty", num: true, render: (x) => num(x.qty) },
        { key: "e", label: "Entry", num: true, render: (x) => money(x.entry_price) },
        { key: "ea", label: "Entered", render: (x) => dateTime(x.entry_at) },
        { key: "x", label: "Exit", num: true, render: (x) => money(x.exit_price) },
        { key: "r", label: "Exit reason", render: (x) => x.exit_reason?.replaceAll("_", " ") ?? "—" },
        { key: "p", label: "Realized P&L", num: true, render: (x) => signedMoney(x.realized_pnl) },
      ]} />
    </>
  );
}

function Orders() {
  const q = useApi<Order[]>("/api/v1/trading/orders?limit=200", 30_000);
  return (
    <>
      <Loading error={q.error} loading={q.loading && !q.data} />
      <DataTable rows={q.data} rowKey={(x) => x.id} empty="No orders yet. Orders appear after a trading cycle proposes an entry or exit and the risk engine approves it." columns={[
        { key: "t", label: "Created", render: (x) => dateTime(x.created_at) },
        { key: "s", label: "Symbol", render: (x) => <strong>{x.symbol}</strong> },
        { key: "side", label: "Side", render: (x) => `${x.side} (${x.intent})` },
        { key: "leg", label: "Leg", render: (x) => x.leg.replaceAll("_", " ") },
        { key: "type", label: "Type", render: (x) => x.order_type },
        { key: "q", label: "Qty", num: true, render: (x) => num(x.qty) },
        { key: "px", label: "Stop / limit", num: true, render: (x) => money(x.stop_price ?? x.limit_price) },
        { key: "status", label: "Status", render: (x) => <StatusBadge status={x.status} /> },
        { key: "f", label: "Filled", num: true, render: (x) => `${num(x.filled_qty)} @ ${money(x.filled_avg_price)}` },
        { key: "err", label: "Error", wrap: true, render: (x) => x.error ?? "" },
      ]} />
    </>
  );
}

function Reconciliations() {
  const q = useApi<ReconciliationSummary[]>("/api/v1/trading/reconciliations?limit=100", 60_000);
  return (
    <>
      <Loading error={q.error} loading={q.loading && !q.data} />
      <DataTable rows={q.data} rowKey={(x) => x.id} empty="No account checks yet. They appear when the worker connects and at its next reconciliation." columns={[
        { key: "t", label: "Started", render: (x) => dateTime(x.started_at) },
        { key: "status", label: "Status", render: (x) => <StatusBadge status={x.status} /> },
        { key: "eq", label: "Equity", num: true, render: (x) => money(x.equity) },
        { key: "pos", label: "Positions", num: true, render: (x) => x.positions_count },
        { key: "oc", label: "Orders checked / updated", num: true, render: (x) => `${x.orders_checked} / ${x.orders_updated}` },
        { key: "d", label: "Discrepancies", num: true, render: (x) => x.discrepancy_count },
        { key: "h", label: "Halt", render: (x) => x.halt_triggered ?? "" },
        { key: "by", label: "By", render: (x) => x.triggered_by },
        { key: "err", label: "Error", wrap: true, render: (x) => x.error ?? "" },
      ]} />
    </>
  );
}

function Notifications() {
  const [status, setStatus] = useState("");
  const q = useApi<Notification[]>(`/api/v1/notifications?limit=200${status ? `&status=${status}` : ""}`, 30_000);
  return (
    <>
      <div className="row" style={{ marginBottom: 12 }}>
        <div>
          <label htmlFor="nstatus">Delivery status</label>
          <select id="nstatus" value={status} onChange={(e) => setStatus(e.target.value)}>
            <option value="">All</option>
            {["sent", "failed", "suppressed", "skipped"].map((s) => <option key={s}>{s}</option>)}
          </select>
        </div>
      </div>
      <Loading error={q.error} loading={q.loading && !q.data} />
      <DataTable rows={q.data} rowKey={(x) => x.id} empty="No matching notifications. Trading events, delivery tests and operational alerts will populate this history." columns={[
        { key: "t", label: "Time", render: (x) => dateTime(x.created_at) },
        { key: "k", label: "Kind", render: (x) => x.kind.replaceAll("_", " ") },
        { key: "sv", label: "Severity", render: (x) => <StatusBadge status={x.severity} /> },
        { key: "ti", label: "Title", wrap: true, render: (x) => <span title={x.body}>{x.title}</span> },
        { key: "st", label: "Delivery", render: (x) => <StatusBadge status={x.status} /> },
        { key: "r", label: "Reason", wrap: true, render: (x) => x.reason ?? "" },
      ]} />
    </>
  );
}

function WorkerRuns() {
  const q = useApi<WorkerRun[]>("/api/v1/trading/worker-runs?limit=100", 60_000);
  return (
    <>
      <Loading error={q.error} loading={q.loading && !q.data} />
      <DataTable rows={q.data} rowKey={(x) => x.id} empty="No worker jobs recorded yet. Check the next job on Autopilot and the shared heartbeat in System health." columns={[
        { key: "t", label: "Started", render: (x) => dateTime(x.started_at) },
        { key: "k", label: "Job", render: (x) => x.kind.replaceAll("_", " ") },
        { key: "slot", label: "Slot", render: (x) => x.slot },
        { key: "status", label: "Status", render: (x) => <StatusBadge status={x.status} /> },
        { key: "by", label: "By", render: (x) => x.triggered_by },
        { key: "err", label: "Error", wrap: true, render: (x) => x.error ?? "" },
      ]} />
    </>
  );
}

export default function Activity() {
  const [tab, setTab] = useState<Tab>("Trades");
  return (
    <div className="stack">
      <div className="page-head"><h1>Trading activity</h1><Link href="/journal">Read full trade explanations in the journal</Link></div>
      <div className="tabs" role="tablist">
        {TABS.map((t) => (
          <button key={t} role="tab" aria-selected={t === tab} className={t === tab ? "active" : undefined} onClick={() => setTab(t)}>{t}</button>
        ))}
      </div>
      <Panel>
        {tab === "Trades" && <Trades />}
        {tab === "Orders" && <Orders />}
        {tab === "Reconciliations" && <Reconciliations />}
        {tab === "Notifications" && <Notifications />}
        {tab === "Worker runs" && <WorkerRuns />}
      </Panel>
    </div>
  );
}
