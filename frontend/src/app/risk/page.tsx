"use client";

import { useSession } from "@/components/Shell";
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

/** Turning trading off is one click for a trader; turning it back on needs an
 *  administrator, a reason and the typed phrase. */
function Controls({ status, reload }: { status: RiskStatus; reload: () => void }) {
  const session = useSession();
  const [error, setError] = useState<string>();
  const [busy, setBusy] = useState(false);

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

  function resume(path: string) {
    return (e: FormEvent<HTMLFormElement>) => {
      e.preventDefault();
      const f = new FormData(e.currentTarget);
      if (String(f.get("phrase")) !== RESUME_PHRASE) return setError(`type ${RESUME_PHRASE} to confirm`);
      void run(path, { reason: String(f.get("reason")).trim(), confirm: true });
    };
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
          <button className="danger" disabled={busy}>Activate kill switch</button>
        </form>
      )}
      {canTrade(session?.role) && !status.kill_switch && (
        <p className="muted small">Blocks every new entry at once. Protective exits keep working.</p>
      )}
      {status.kill_switch && !isAdmin(session?.role) && <p className="muted">Only an administrator can turn the kill switch off.</p>}
      {status.kill_switch && isAdmin(session?.role) && (
        <ResumeForm id="ks-off" label="Turn kill switch off" busy={busy} onSubmit={resume("/api/v1/risk/kill-switch/deactivate")} />
      )}
      {status.halted && isAdmin(session?.role) && (
        <ResumeForm id="halt" label="Reset the halt" busy={busy} onSubmit={resume("/api/v1/risk/halt/reset")} />
      )}
      {error && <p className="error" role="alert">{error}</p>}
      <p className="note">Risk limits are set in config/trading.yaml and change only with an edit and a restart; nothing on this dashboard can change them.</p>
    </Panel>
  );
}

function ResumeForm({ id, label, busy, onSubmit }: { id: string; label: string; busy: boolean; onSubmit: (e: FormEvent<HTMLFormElement>) => void }) {
  return (
    <form onSubmit={onSubmit} className="row" style={{ marginBottom: 12 }}>
      <div style={{ flex: 1, minWidth: 200 }}>
        <label htmlFor={`${id}-reason`}>Reason</label>
        <input id={`${id}-reason`} name="reason" minLength={3} maxLength={500} required style={{ width: "100%" }} />
      </div>
      <div>
        <label htmlFor={`${id}-phrase`}>Type {RESUME_PHRASE}</label>
        <input id={`${id}-phrase`} name="phrase" autoComplete="off" required />
      </div>
      <button className="primary" disabled={busy}>{label}</button>
    </form>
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
            <Tile label="Drawdown" value={pct(a?.drawdown_pct)} sub={`Peak ${money(a?.peak_equity)}`} />
            <Tile label="Gross exposure" value={money(a?.gross_exposure, 0)} sub={`${num(a?.positions)} positions`} />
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
        <DataTable rows={decisions.data} rowKey={(x) => x.id} empty="No decisions yet." columns={[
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
