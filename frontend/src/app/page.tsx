"use client";

import { EquityChart, type EquityPoint } from "@/components/EquityChart";
import { Badge, DataTable, Loading, Panel, StatusBadge, Tile } from "@/components/ui";
import { dateTime, money, num, pct } from "@/lib/format";
import type { Notification, RiskStatus, Trade, TradingStatus } from "@/lib/types";
import { useApi } from "@/lib/useApi";
import { useState } from "react";

const RANGES = [30, 90, 365] as const;

export default function Overview() {
  const [days, setDays] = useState<number>(90);
  const trading = useApi<TradingStatus>("/api/v1/trading/status", 30_000);
  const risk = useApi<RiskStatus>("/api/v1/risk/status", 30_000);
  const equity = useApi<EquityPoint[]>(`/api/v1/trading/equity?days=${days}`, 60_000);
  const open = useApi<Trade[]>("/api/v1/trading/trades?status=open&limit=100", 30_000);
  const notes = useApi<Notification[]>("/api/v1/notifications?limit=8", 30_000);

  const acct = risk.data?.account;
  const t = trading.data;
  const r = risk.data;

  return (
    <div className="stack">
      <div className="page-head">
        <div>
          <h1>Overview</h1>
          <p className="muted small" style={{ margin: 0 }}>{t?.note}</p>
        </div>
        {r && (
          r.kill_switch ? <Badge tone="critical">Kill switch on</Badge>
          : r.halted ? <Badge tone="critical">Trading halted: {r.halt_reason}</Badge>
          : r.trading_allowed ? <Badge tone="good">New entries allowed</Badge>
          : <Badge tone="warning">New entries blocked</Badge>
        )}
      </div>
      <Loading error={trading.error ?? risk.error} />
      <div className="grid tiles">
        <Tile label="Equity" value={money(acct?.equity)} sub={acct ? `as of ${dateTime(acct.ts)}` : "no snapshot yet"} />
        <Tile label="Cash" value={money(acct?.cash)} sub={`Buying power ${money(acct?.buying_power)}`} />
        <Tile label="Daily loss" value={pct(acct?.daily_loss_pct)} sub="vs previous session close" />
        <Tile label="Drawdown from peak" value={pct(acct?.drawdown_pct)} sub={`Peak ${money(acct?.peak_equity)}`} />
        <Tile label="Open trades" value={num(t?.open_trades)} sub={`${num(t?.open_orders)} open orders`} />
        <Tile
          label="Broker"
          value={t ? t.broker : "—"}
          sub={t ? (t.broker_configured ? (t.broker_paper ? "paper account" : "live account") : "not configured") : undefined}
        />
      </div>
      <Panel
        title="Account equity"
        actions={
          <div className="tabs" role="group" aria-label="Time range" style={{ margin: 0 }}>
            {RANGES.map((d) => (
              <button key={d} className={d === days ? "active" : undefined} aria-pressed={d === days} onClick={() => setDays(d)}>
                {d}d
              </button>
            ))}
          </div>
        }
      >
        <Loading error={equity.error} loading={equity.loading && !equity.data} />
        {equity.data && <EquityChart points={equity.data} />}
        <p className="muted small">From broker account snapshots taken at each reconciliation. Paper equity reflects simulated fills.</p>
      </Panel>
      <div className="grid cols-2">
        <Panel title="Open trades">
          <Loading error={open.error} />
          <DataTable
            rows={open.data}
            rowKey={(x) => x.id}
            empty="No open trades."
            columns={[
              { key: "s", label: "Symbol", render: (x) => <strong>{x.symbol}</strong> },
              { key: "st", label: "Strategy", render: (x) => x.strategy ?? "—" },
              { key: "q", label: "Qty", num: true, render: (x) => num(x.qty) },
              { key: "e", label: "Entry", num: true, render: (x) => money(x.entry_price) },
              { key: "sl", label: "Stop", num: true, render: (x) => money(x.stop_price) },
              { key: "tg", label: "Target", num: true, render: (x) => money(x.target_price) },
            ]}
          />
        </Panel>
        <Panel title="Recent notifications">
          <Loading error={notes.error} />
          <DataTable
            rows={notes.data}
            rowKey={(x) => x.id}
            empty="No notifications yet."
            columns={[
              { key: "t", label: "Time", render: (x) => dateTime(x.created_at) },
              { key: "sv", label: "Severity", render: (x) => <StatusBadge status={x.severity} /> },
              { key: "ti", label: "Event", wrap: true, render: (x) => x.title },
              { key: "st", label: "Delivery", render: (x) => <StatusBadge status={x.status} /> },
            ]}
          />
        </Panel>
      </div>
      {t?.latest_cycle && (
        <p className="muted small">
          Latest trading cycle: {dateTime(t.latest_cycle.started_at)} ({t.latest_cycle.status}). Latest reconciliation:{" "}
          {dateTime(t.latest_reconciliation?.started_at)}. Realized P&amp;L per strategy is on the Strategies page.
        </p>
      )}
    </div>
  );
}
