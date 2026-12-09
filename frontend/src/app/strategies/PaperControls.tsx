"use client";

import { useState } from "react";
import type { SettingsState } from "@/app/config/PaperSettings";
import { ConfirmAction } from "@/components/ConfirmAction";
import { useSession } from "@/components/Shell";
import { Term } from "@/components/Term";
import { DataTable, Loading, Panel } from "@/components/ui";
import { canTrade, isAdmin, post } from "@/lib/api";
import { dateTime, num, pct, signedMoney } from "@/lib/format";
import type { PaperStrategies, PaperStrategy } from "@/lib/operator";
import { useApi } from "@/lib/useApi";

function Toggle({ strategy, state, reload }: { strategy: PaperStrategy; state: SettingsState; reload: () => void }) {
  const [preview, setPreview] = useState<{ changes: { path: string; before: unknown; after: unknown }[] }>();
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string>();
  const patch = { strategies: { [strategy.strategy]: { enabled: !strategy.configured_enabled } } };
  const verb = strategy.configured_enabled ? "Disable" : "Enable";
  async function run(task: () => Promise<void>) {
    setBusy(true); setError(undefined);
    try { await task(); } catch (cause) { setError(cause instanceof Error ? cause.message : "The strategy change was not confirmed. Reload saved settings."); setPreview(undefined); }
    finally { setBusy(false); }
  }
  return <div className="stack">
    <button disabled={busy || !state.writable} onClick={() => void run(async () => {
      setPreview(await post("/api/v1/settings/preview", { expected_version: state.version, patch }));
    })}>Review: {verb.toLowerCase()} {strategy.strategy.replaceAll("_", " ")}</button>
    {preview && <form className="stack" onSubmit={(event) => {
      event.preventDefault(); void run(async () => {
        await post("/api/v1/settings", { expected_version: state.version, patch, reason: reason.trim() }); setPreview(undefined); reload();
      });
    }}><p>Version {state.version}. {preview.changes.map((change) => `${change.path}: ${String(change.before)} → ${String(change.after)}`).join("; ")}</p>
      {strategy.benched && <p className="note">Changing this setting does not remove the auto-bench. Resume it separately after reviewing the paper evidence.</p>}
      <label>Reason<input required minLength={3} maxLength={500} value={reason} onChange={(event) => setReason(event.target.value)} disabled={busy} /></label>
      <button className="primary" disabled={busy || reason.trim().length < 3}>Save reviewed strategy setting</button>
    </form>}<Loading error={error} />
  </div>;
}
export function PaperControls() {
  const session = useSession();
  const paper = useApi<PaperStrategies>("/api/v1/autopilot/strategies", 60_000);
  const settings = useApi<SettingsState>("/api/v1/settings");
  function reload() { paper.reload(); settings.reload(); }
  return <Panel title="After-cost paper evidence and auto-bench">
    <Loading error={paper.error ?? settings.error} loading={paper.loading && !paper.data} />
    {paper.data && <>
      <p className="note">{paper.data.note} Auto-bench is {paper.data.auto_disable_strategy ? "on" : "off"}: at least {paper.data.min_closed_trades} priced closed trades, negative after-cost expectancy or drawdown above {pct(paper.data.max_drawdown_pct)}. It can only disable. Simulator practice is shown separately from an Alpaca paper account.</p>
      {paper.data.strategies.map((strategy) => <section key={strategy.strategy} className="panel stack">
        <h3>{strategy.strategy.replaceAll("_", " ")}</h3>
        <p>{strategy.enabled ? "Available for new signals" : "New signals disabled"} · configured {strategy.configured_enabled ? "on" : "off"} · {strategy.benched ? `benched: ${strategy.reason ?? "reason missing"}` : "not benched"}.</p>
        {strategy.updated_at && <p className="small muted">Last control change by {strategy.updated_by ?? "unknown"} at {dateTime(strategy.updated_at)}.</p>}
        <DataTable rows={strategy.performance} rowKey={(row) => `${row.broker}-${row.category}`} empty="No closed trades in this run yet. After-cost evidence fills as approved trades close; no estimate is substituted for missing history." columns={[
          { key: "kind", label: "Account evidence", render: (row) => `${row.broker} · ${row.category}` },
          { key: "count", label: "Priced closed trades", render: (row) => row.trade_count },
          { key: "expectancy", label: <Term name="expectancy" />, render: (row) => signedMoney(row.expectancy_after_costs) },
          { key: "win", label: <Term name="win-rate" />, render: (row) => pct(row.win_rate) },
          { key: "profit", label: <Term name="profit-factor" />, render: (row) => row.profit_factor_note ?? num(row.profit_factor, 2) },
          { key: "drawdown", label: <Term name="drawdown" />, render: (row) => pct(row.max_drawdown_pct) },
          { key: "missing", label: "Unpriced closed trades", render: (row) => row.unpriced_closed_trades },
        ]} />
        {isAdmin(session?.role) && settings.data && <Toggle key={`${strategy.strategy}-${strategy.configured_enabled}-${settings.data.version}`} strategy={strategy} state={settings.data} reload={reload} />}
        {strategy.benched && canTrade(session?.role) && <ConfirmAction label={`Resume benched ${strategy.strategy.replaceAll("_", " ")}`} phrase="RESUME STRATEGY" disabled={paper.data?.mode !== "paper" || !strategy.configured_enabled} onConfirm={async (reason) => {
          await post(`/api/v1/autopilot/strategies/${encodeURIComponent(strategy.strategy)}/resume`, { reason }); reload();
        }}><p>This is a human override of the bench, not proof that the strategy works. It never raises allocation or bypasses a risk check. If its configured setting is off, enable it first.</p></ConfirmAction>}
      </section>)}
    </>}
  </Panel>;
}
