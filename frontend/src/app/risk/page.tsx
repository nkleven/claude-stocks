"use client";

import { useSession } from "@/components/Shell";
import Link from "next/link";
import { ConfirmAction } from "@/components/ConfirmAction";
import { Term } from "@/components/Term";
import { Badge, DataTable, Loading, Panel, Tile } from "@/components/ui";
import { canTrade, isAdmin, post } from "@/lib/api";
import { dateTime, money, num, pct } from "@/lib/format";
import type { RiskDecision, RiskStatus } from "@/lib/types";
import { useApi } from "@/lib/useApi";
import { useState, type FormEvent } from "react";

const RESUME_PHRASE = "RESUME TRADING";

function fmtLimit(key: string, v: unknown): string {
  if (typeof v === "number") return /pct|fraction|participation/.test(key) ? pct(v) : num(v, Number.isInteger(v) ? 0 : 2);
  if (typeof v === "boolean") return v ? "yes" : "no";
  if (v === null || v === undefined) return "—";
  return typeof v === "object" ? JSON.stringify(v) : String(v);
}

function Controls({ status, reload }: { status: RiskStatus; reload: () => void }) {
  const session = useSession();
  const [error, setError] = useState<string>();
  const [busy, setBusy] = useState(false);
  const system = useApi<{ trading_mode: string }>("/api/v1/system/status");
  const writable = system.data?.trading_mode === "paper";

  async function run(path: string, body: object) {
    setBusy(true);
    setError(undefined);
    try {
      await post(path, body);
      reload();
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  }

  function stop(e: FormEvent<HTMLFormElement>) {
    e.preventDefault();
    const reason = String(new FormData(e.currentTarget).get("reason")).trim();
    void run("/api/v1/risk/kill-switch/activate", { reason });
  }

  async function resume(path: string, reason: string) {
    await post(path, { reason, confirm: true }); reload();
  }

  return (
    <Panel title="Controls">
      {!canTrade(session?.role) && <p className="muted">Viewers cannot change controls.</p>}
      {canTrade(session?.role) && !status.kill_switch && (
        <form onSubmit={stop} className="row">
          <div style={{ flex: 1, minWidth: 220 }}>
            <label htmlFor="ks-reason">Reason</label>
            <input id="ks-reason" name="reason" minLength={3} maxLength={500} required style={{ width: "100%" }} />
          </div>
          <button className="danger" disabled={busy || !writable}>Activate kill switch</button>
        </form>
      )}
      {canTrade(session?.role) && !status.kill_switch && (
        <p className="muted small">Blocks all new orders, including app-submitted closes. Existing broker-held stops remain in place. To stop entries while continuing managed exits, use Pause on Autopilot.</p>
      )}
      {status.kill_switch && !isAdmin(session?.role) && <p className="muted">Only an administrator can turn the kill switch off.</p>}
      {status.kill_switch && isAdmin(session?.role) && (
        <ConfirmAction label="Turn kill switch off" phrase={RESUME_PHRASE} disabled={busy || !writable} onConfirm={(reason) => resume("/api/v1/risk/kill-switch/deactivate", reason)}><p>This permits new order requests again. It does not remove other halts, a manual pause, broker checks or risk limits. Check account protection and reconciliation first.</p></ConfirmAction>
      )}
      {status.halted && isAdmin(session?.role) && (
        <ConfirmAction label="Reset the halt" phrase={RESUME_PHRASE} disabled={busy || !writable} onConfirm={(reason) => resume("/api/v1/risk/halt/reset", reason)}><p>This clears the automatic halt after administrator review. It does not disable risk checks, turn off the kill switch or clear a manual pause. A new breach can halt entries again.</p></ConfirmAction>
      )}
      {error && <p className="error" role="alert">{error}</p>}
      <Loading error={system.error} />
      <p className="note"><Link href="/config">Review settings</Link> to tighten paper limits without a restart. Every saved change is versioned and audited; installation and hard ceilings still apply.</p>
    </Panel>
  );
}

export default function Risk() {
  const status = useApi<RiskStatus>("/api/v1/risk/status", 15_000);
  const decisions = useApi<RiskDecision[]>("/api/v1/risk/decisions?limit=100", 60_000);
  const s = status.data;
  const a = s?.account;
  return (
    <div className="stack">
      <div className="page-head"><h1>Risk</h1></div>
      <Loading error={status.error} loading={status.loading && !s} />
      {s && (
        <>
          <div className="grid tiles">
            <Tile label="Kill switch" value={s.kill_switch ? <Badge tone="critical">ON</Badge> : <Badge tone="good">off</Badge>}
              sub={s.kill_switch ? `${s.kill_switch_reason ?? ""} (${s.kill_switch_by ?? "?"}, ${dateTime(s.kill_switch_at)})` : undefined} />
            <Tile label="Automatic halt" value={s.halted ? <Badge tone="critical">HALTED</Badge> : <Badge tone="good">none</Badge>}
              sub={s.halted ? `${s.halt_reason} since ${dateTime(s.halted_at)}` : s.last_reset_at ? `last reset ${dateTime(s.last_reset_at)} by ${s.last_reset_by}` : undefined} />
            <Tile label="New entries" value={s.trading_allowed ? <Badge tone="good">allowed</Badge> : <Badge tone="critical">blocked</Badge>}
              sub={`Exits ${s.exits_allowed ? "allowed" : "blocked"}`} />
            <Tile label="Daily loss" value={pct(a?.daily_loss_pct)} sub={`Reference ${money(a?.daily_reference_equity)}`} />
            <Tile label={<Term name="drawdown" />} value={pct(a?.drawdown_pct)} sub={`Peak ${money(a?.peak_equity)}`} />
            <Tile label={<Term name="exposure" />} value={money(a?.gross_exposure, 0)} sub={`${num(a?.positions)} positions`} />
          </div>
          <div className="grid cols-2">
            <Controls status={s} reload={status.reload} />
            <Panel title="Limits in force">
              <div className="table-wrap">
                <table>
                  <tbody>
                    {Object.entries(s.limits).map(([k, v]) => (
                      <tr key={k}><th scope="row">{k.replaceAll("_", " ")}</th><td className="num">{fmtLimit(k, v)}</td></tr>
                    ))}
                  </tbody>
                </table>
              </div>
              <p className="muted small">Config {s.config_sha256.slice(0, 12)}</p>
            </Panel>
          </div>
        </>
      )}
      <Panel title="Recent risk decisions">
        <Loading error={decisions.error} />
        <DataTable rows={decisions.data} rowKey={(x) => x.id} empty="No risk decisions yet. Each proposed order records its checks here on the next trading cycle." columns={[
          { key: "t", label: "Decided", render: (x) => dateTime(x.decided_at) },
          { key: "s", label: "Symbol", render: (x) => <strong>{x.symbol}</strong> },
          { key: "side", label: "Side", render: (x) => `${x.side} (${x.intent})` },
          { key: "st", label: "Strategy", render: (x) => x.strategy ?? "—" },
          { key: "a", label: "Result", render: (x) => x.approved ? <Badge tone="good">approved</Badge> : <Badge tone="critical">rejected</Badge> },
          { key: "q", label: "Qty (approved / requested)", num: true, render: (x) => `${x.approved_qty} / ${x.requested_qty ?? "auto"}` },
          { key: "b", label: "Binding limit", render: (x) => x.binding_limit ?? "—" },
          { key: "f", label: "Failed checks", wrap: true, render: (x) => x.failed.join(", ") || "—" },
        ]} />
      </Panel>
    </div>
  );
}
