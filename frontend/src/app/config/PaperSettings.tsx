"use client";

import { useRef, useState } from "react";
import { useSession } from "@/components/Shell";
import { DataTable, Loading, Panel } from "@/components/ui";
import { canTrade, isAdmin, post } from "@/lib/api";
import { dateTime } from "@/lib/format";
import { useApi } from "@/lib/useApi";

export const RISK_FIELDS = [
  ["max_risk_per_trade_pct", "Risk per trade", "percent"],
  ["max_open_positions", "Open positions", "count"],
  ["max_position_pct", "One position's share of equity", "percent"],
  ["max_gross_exposure_pct", "Total invested share of equity", "percent"],
  ["max_daily_loss_pct", "Daily loss before entries pause", "percent"],
  ["max_drawdown_pct", "Peak-to-trough loss before a halt", "percent"],
  ["max_portfolio_risk_pct", "Total open risk", "percent"],
  ["max_sector_exposure_pct", "One sector's share of equity", "percent"],
  ["max_correlated_exposure_pct", "Similar positions' share of equity", "percent"],
  ["max_orders_per_day", "Orders per day", "count"],
  ["max_participation_of_adv", "Share of a stock's daily volume", "percent"],
  ["min_avg_dollar_volume", "Minimum daily dollar volume", "dollars"],
] as const;
type RiskField = typeof RISK_FIELDS[number][0];
type Risk = Record<RiskField, number>;
interface Config {
  ai: { weekly_maintenance_enabled: boolean; auto_promote_in_paper: boolean; paper_promotion_margin: number };
  risk: Risk;
  schedule: { trading_window_start: string; trading_window_end: string };
  autopilot: {
    universe_mode: string; max_scanner_symbols: number; auto_clear_daily_loss_halt: boolean;
    auto_disable_strategy: boolean; strategy_min_closed_trades: number; strategy_max_drawdown_pct: number;
  };
  strategies: Record<string, { enabled: boolean }>;
  notifications: {
    enabled: boolean; min_severity: string; disabled_kinds: string[]; dedup_minutes: number; max_per_hour: number;
    routes?: Record<string, ("email" | "webhook")[]>;
  };
}
export interface SettingsState {
  version: number; writable: boolean; base_changed: boolean; config_sha256: string;
  overlay_error?: string | null; apply_error?: string | null;
  config: Config; defaults: Config; risk_ceilings: Risk; notification_kinds: string[];
}
export interface Profile { name: string; description: string; risk: Risk; capped_fields: string[] }
interface Version { version: number; actor: string; reason: string; created_at: string }
interface Preview { changes: { path: string; before: unknown; after: unknown }[] }
interface Bench { strategies: { strategy: string; benched: boolean; reason: string | null }[] }
interface Reset {
  id: string; expected_run_id: number; label: string; reason: string; error: string | null;
}
interface Runs {
  reset_available: boolean;
  active: { id: number; label: string; broker: string | null };
  pending: Reset | null;
  runs: { id: number; label: string; broker: string; ended_at: string | null }[];
}

function patch(config: Config) {
  return {
    ai: config.ai,
    risk: Object.fromEntries(RISK_FIELDS.map(([key]) => [key, config.risk[key]])),
    schedule: {
      trading_window_start: config.schedule.trading_window_start,
      trading_window_end: config.schedule.trading_window_end,
    },
    strategies: Object.fromEntries(Object.entries(config.strategies).map(([name, value]) => [name, { enabled: value.enabled }])),
    autopilot: {
      universe_mode: config.autopilot.universe_mode,
      max_scanner_symbols: config.autopilot.max_scanner_symbols,
      auto_clear_daily_loss_halt: config.autopilot.auto_clear_daily_loss_halt,
      auto_disable_strategy: config.autopilot.auto_disable_strategy,
      strategy_min_closed_trades: config.autopilot.strategy_min_closed_trades,
      strategy_max_drawdown_pct: config.autopilot.strategy_max_drawdown_pct,
    },
    notifications: {
      enabled: config.notifications.enabled, min_severity: config.notifications.min_severity,
      disabled_kinds: config.notifications.disabled_kinds,
      dedup_minutes: config.notifications.dedup_minutes, max_per_hour: config.notifications.max_per_hour,
      routes: config.notifications.routes ?? {},
    },
  };
}

export function SettingsEditor({ state, profiles, saved, reload }: {
  state: SettingsState; profiles: Profile[]; saved: (message: string) => void; reload: () => void;
}) {
  const session = useSession();
  const history = useApi<Version[]>("/api/v1/settings/versions");
  const benches = useApi<Bench>("/api/v1/autopilot/strategies");
  const [draft, setDraft] = useState(state.config);
  const [reason, setReason] = useState("");
  const [resume, setResume] = useState<string[]>([]);
  const [preview, setPreview] = useState<Preview>();
  const [rollback, setRollback] = useState<number>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string>();
  const editable = state.writable && isAdmin(session?.role);
  function change(config: Config) {
    setDraft(config);
    setPreview(undefined);
    setRollback(undefined);
  }
  async function review(target?: number) {
    setBusy(true); setError(undefined); setPreview(undefined);
    try {
      const path = target === undefined ? "/api/v1/settings/preview" : `/api/v1/settings/rollback/${target}/preview`;
      const result = await post<Preview>(path, { expected_version: state.version, patch: target === undefined ? patch(draft) : {} });
      setRollback(target); setPreview(result);
    } catch (e) { setError((e as Error).message); }
    finally { setBusy(false); }
  }
  async function save() {
    setBusy(true); setError(undefined);
    try {
      if (rollback === undefined) {
        await post("/api/v1/settings", {
          expected_version: state.version, patch: patch(draft), reason, resume_benched: resume,
        });
      } else {
        await post(`/api/v1/settings/rollback/${rollback}`, { expected_version: state.version, reason });
      }
      saved("Settings saved. The worker applies them at its next tick; in-flight work keeps its recorded configuration.");
    } catch (e) { setError((e as Error).message); setPreview(undefined); }
    finally { setBusy(false); }
  }
  const changes = [
    ...(preview?.changes ?? []),
    ...(rollback === undefined ? resume.map((name) => ({
      path: `strategy_controls.${name}.benched`, before: true, after: false,
    })) : []),
  ];
  return <>
    {!editable && <p className="note">{state.writable ? "Only an administrator can edit these settings." : "This mode is read-only. Paper automation cannot change it."}</p>}
    {state.overlay_error && <p className="error" role="alert">The saved settings no longer pass validation ({state.overlay_error}). The installation defaults or last good settings stay in effect. Roll back to an earlier version or save a correction.</p>}
    {state.apply_error && !state.overlay_error && <p className="error" role="alert">Settings or connections could not be applied ({state.apply_error}). The last good configuration stays in effect.</p>}
    {state.base_changed && <p className="note">Installation defaults changed since the last version. Review the current limits before saving.</p>}
    <Panel title="Risk profiles">
      <p className="muted">Presets are limits, not targets or promises of profit. Balanced keeps {state.defaults.risk.max_open_positions} positions by default; the reviewed installation ceiling is {state.risk_ceilings.max_open_positions}. Other limits still apply.</p>
      <div className="grid settings-profiles">{profiles.map((profile) => (
        <section className="panel" key={profile.name}>
          <h3>{profile.name[0].toUpperCase() + profile.name.slice(1)}</h3>
          <p>{profile.description}</p>
          <p>{profile.risk.max_risk_per_trade_pct * 100}% risk per trade · {profile.risk.max_open_positions} positions · {profile.risk.max_gross_exposure_pct * 100}% invested · {profile.risk.max_daily_loss_pct * 100}% daily loss · {profile.risk.max_drawdown_pct * 100}% peak-to-trough loss</p>
          {profile.capped_fields.length > 0 && <p className="note">Reduced to this installation&apos;s stricter ceilings: {profile.capped_fields.join(", ")}.</p>}
          <details><summary>All exact limits</summary><dl>{RISK_FIELDS.map(([key, label, unit]) => <div key={key}><dt>{label}</dt><dd>{(profile.risk[key] * (unit === "percent" ? 100 : 1)).toLocaleString()}{unit === "percent" ? "%" : ""}</dd></div>)}</dl></details>
          <button type="button" disabled={!editable || busy} onClick={() => change({ ...draft, risk: profile.risk })}>Use {profile.name} preset</button>
        </section>
      ))}</div>
    </Panel>
    <form className="stack" onSubmit={(event) => { event.preventDefault(); void review(); }}>
      <fieldset disabled={!editable || busy} className="settings-fieldset stack">
        <Panel title="Risk limits">
          <p className="muted">Percentages are of account equity unless stated otherwise. The server independently checks every value against the installation and hard ceilings.</p>
          <div className="grid settings-fields">{RISK_FIELDS.map(([key, label, unit]) => {
            const scale = unit === "percent" ? 100 : 1;
            const value = draft.risk[key] * scale;
            const ceiling = state.risk_ceilings[key] * scale;
            const floor = unit === "dollars";
            return <label key={key}>{label}{unit === "percent" ? " (%)" : ""}
              <input type="number" required step={unit === "count" ? 1 : "any"}
                min={floor ? ceiling : unit === "count" ? 1 : Number.MIN_VALUE} max={floor ? undefined : ceiling}
                value={Number.isFinite(value) ? Number(value.toPrecision(12)) : ""}
                onChange={(e) => change({ ...draft, risk: { ...draft.risk, [key]: e.target.valueAsNumber / scale } })} />
              <span className="small">{floor ? "Minimum" : "Maximum"}: {ceiling.toLocaleString()}{unit === "percent" ? "%" : ""}</span>
            </label>;
          })}</div>
        </Panel>
        <Panel title="Strategies">
          <p>No strategy passed walk-forward validation. Paper trading gathers evidence; it does not establish profitability. Disabling entries never removes protective stops or the shared exit policy.</p>
          <Loading error={benches.error} />
          {Object.entries(draft.strategies).map(([name, strategy]) => {
            const bench = benches.data?.strategies.find((row) => row.strategy === name && row.benched);
            return <div key={name}>
              <label className="row"><input type="checkbox" checked={strategy.enabled} onChange={(e) => {
                const enabled = e.target.checked;
                change({ ...draft, strategies: { ...draft.strategies, [name]: { enabled } } });
                if (!enabled) setResume(resume.filter((value) => value !== name));
              }} />Enable new entries: {name.replaceAll("_", " ")}</label>
              {bench && <div className="note"><p>Auto-benched: {bench.reason}</p>
                <label className="row"><input type="checkbox" disabled={!strategy.enabled} checked={resume.includes(name)} onChange={(e) => {
                  setResume(e.target.checked ? [...resume, name] : resume.filter((value) => value !== name));
                  setPreview(undefined); setRollback(undefined);
                }} />Explicitly resume {name.replaceAll("_", " ")} with a fresh auto-bench sample</label>
              </div>}
            </div>;
          })}
        </Panel>
        <Panel title="Advisory model lifecycle (paper only)">
          <p>Off by default. Weekly research trains the 2/5/10-session suite after ingestion and reports. Models remain challengers; none can place orders or relax risk limits.</p>
          <label className="row"><input type="checkbox" checked={draft.ai.weekly_maintenance_enabled} onChange={(e) => change({ ...draft, ai: { ...draft.ai, weekly_maintenance_enabled: e.target.checked, auto_promote_in_paper: e.target.checked && draft.ai.auto_promote_in_paper } })} />Enable weekly paper model research</label>
          <label className="row"><input type="checkbox" disabled={!draft.ai.weekly_maintenance_enabled} checked={draft.ai.auto_promote_in_paper} onChange={(e) => change({ ...draft, ai: { ...draft.ai, auto_promote_in_paper: e.target.checked } })} />Opt in to automatic paper promotion</label>
          <label>Minimum improvement in both calibration error and Brier score (%)
            <input type="number" required step="any" min={state.defaults.ai.paper_promotion_margin * 100} max={50} value={draft.ai.paper_promotion_margin * 100} onChange={(e) => change({ ...draft, ai: { ...draft.ai, paper_promotion_margin: e.target.valueAsNumber / 100 } })} />
          </label>
          <p className="small muted">Improvement must exceed this margin on identical purged out-of-sample folds, with real data, persistent signing, adequate champion monitoring and no drift alerts. An administrator must establish the first champion. Regression models remain for human review because probability calibration and Brier score do not apply. Turning research off also turns automatic promotion off. Review and rollback are on <a href="/ai">AI analysis</a>.</p>
        </Panel>
        <Panel title="Session and autopilot">
          <div className="grid settings-fields">
            <label>Watchlist source<select value={draft.autopilot.universe_mode} onChange={(e) => change({ ...draft, autopilot: { ...draft.autopilot, universe_mode: e.target.value } })}>
              <option value="both">Static symbols + scanner</option><option value="static">Static symbols</option><option value="scanner">Scanner candidates</option>
            </select></label>
            <label>Maximum scanner symbols<input type="number" required min={1} max={state.defaults.autopilot.max_scanner_symbols} value={draft.autopilot.max_scanner_symbols} onChange={(e) => change({ ...draft, autopilot: { ...draft.autopilot, max_scanner_symbols: e.target.valueAsNumber } })} /></label>
            <label>Entries start (New York time)<input type="time" required min={state.defaults.schedule.trading_window_start} max={state.defaults.schedule.trading_window_end} value={draft.schedule.trading_window_start} onChange={(e) => change({ ...draft, schedule: { ...draft.schedule, trading_window_start: e.target.value } })} /></label>
            <label>Entries end (New York time)<input type="time" required min={state.defaults.schedule.trading_window_start} max={state.defaults.schedule.trading_window_end} value={draft.schedule.trading_window_end} onChange={(e) => change({ ...draft, schedule: { ...draft.schedule, trading_window_end: e.target.value } })} /></label>
          </div>
          <p className="note">Today&apos;s watchlist is frozen. Universe changes affect the next unfrozen session. Trading windows may only be narrowed.</p>
          <label className="row"><input type="checkbox" checked={draft.autopilot.auto_clear_daily_loss_halt} onChange={(e) => change({ ...draft, autopilot: { ...draft.autopilot, auto_clear_daily_loss_halt: e.target.checked } })} />Clear yesterday&apos;s daily-loss halt only after clean pre-open and opening reconciliations. Never clear a drawdown halt or kill switch.</label>
          <label className="row"><input type="checkbox" checked={draft.autopilot.auto_disable_strategy} onChange={(e) => change({ ...draft, autopilot: { ...draft.autopilot, auto_disable_strategy: e.target.checked } })} />Automatically bench a strategy with negative after-cost results or excessive realized losses</label>
          <div className="grid settings-fields">
            <label>Closed trades before auto-bench review<input type="number" required min={state.defaults.autopilot.strategy_min_closed_trades} max={10000} value={draft.autopilot.strategy_min_closed_trades} onChange={(e) => change({ ...draft, autopilot: { ...draft.autopilot, strategy_min_closed_trades: e.target.valueAsNumber } })} /></label>
            <label>Strategy peak-to-trough loss limit (%)<input type="number" required step="any" min={Number.MIN_VALUE} max={state.defaults.autopilot.strategy_max_drawdown_pct * 100} value={draft.autopilot.strategy_max_drawdown_pct * 100} onChange={(e) => change({ ...draft, autopilot: { ...draft.autopilot, strategy_max_drawdown_pct: e.target.valueAsNumber / 100 } })} /></label>
          </div>
          <p className="small muted">Auto-bench uses the smaller of the strategy loss limit and the account loss limit.</p>
        </Panel>
        <Panel title="Notification routing">
          <label className="row"><input type="checkbox" checked={draft.notifications.enabled} onChange={(e) => change({ ...draft, notifications: { ...draft.notifications, enabled: e.target.checked } })} />Deliver notifications through configured channels (every event remains stored)</label>
          <div className="grid settings-fields">
            <label>Minimum delivered severity<select value={draft.notifications.min_severity} onChange={(e) => change({ ...draft, notifications: { ...draft.notifications, min_severity: e.target.value } })}><option value="info">Information and above</option><option value="warning">Warnings and critical</option><option value="critical">Critical only</option></select></label>
            <label>Duplicate window (minutes)<input type="number" required min={0} max={1440} value={draft.notifications.dedup_minutes} onChange={(e) => change({ ...draft, notifications: { ...draft.notifications, dedup_minutes: e.target.valueAsNumber } })} /></label>
            <label>Non-critical messages per hour<input type="number" required min={1} max={1000} value={draft.notifications.max_per_hour} onChange={(e) => change({ ...draft, notifications: { ...draft.notifications, max_per_hour: e.target.valueAsNumber } })} /></label>
          </div>
          <details><summary>Events to deliver</summary>{state.notification_kinds.map((kind) => <label className="row" key={kind}><input type="checkbox" checked={!draft.notifications.disabled_kinds.includes(kind)} onChange={(e) => change({ ...draft, notifications: { ...draft.notifications, disabled_kinds: e.target.checked ? draft.notifications.disabled_kinds.filter((value) => value !== kind) : [...draft.notifications.disabled_kinds, kind] } })} />{kind.replaceAll("_", " ")}</label>)}</details>
          <details><summary>Destination channels per event</summary>
            <p>Unchecked channels receive nothing for that event. A selected channel must also be connected. Test messages check every configured channel, regardless of these routes.</p>
            {state.notification_kinds.map((kind) => <div key={kind}><strong>{kind.replaceAll("_", " ")}</strong><div className="row">{(["email", "webhook"] as const).map((channel) => {
              const selected = draft.notifications.routes?.[kind] ?? ["email", "webhook"];
              return <label className="row" key={channel}><input type="checkbox" aria-label={`Send ${kind.replaceAll("_", " ")} via ${channel}`} checked={selected.includes(channel)} onChange={(event) => change({ ...draft, notifications: { ...draft.notifications, routes: { ...draft.notifications.routes, [kind]: event.target.checked ? [...selected, channel] : selected.filter((item) => item !== channel) } } })} />{channel === "email" ? "E-mail" : "Webhook"}</label>;
            })}</div></div>)}
          </details>
          <p className="small muted">Channel destinations and credentials are managed separately, never in this settings payload.</p>
        </Panel>
        <Panel title="Review and save">
          <label>Why are you making this change?<input required minLength={3} maxLength={500} value={reason} onChange={(e) => setReason(e.target.value)} /></label>
          <button type="submit">Review changes</button>
          {preview && <div className="stack" aria-live="polite">
            <p>{rollback === undefined ? "Proposed changes" : `Restore version ${rollback} as a new version`}. Version {state.version} must still be current when you confirm.</p>
            <DataTable rows={changes} rowKey={(row) => row.path} empty="No changes to save." columns={[
              { key: "path", label: "Setting", wrap: true, render: (row) => row.path },
              { key: "before", label: "Before", render: (row) => JSON.stringify(row.before) },
              { key: "after", label: "After", render: (row) => JSON.stringify(row.after) },
            ]} />
            <button type="button" className="primary" disabled={!changes.length || reason.trim().length < 3} onClick={() => void save()}>Confirm and save</button>
          </div>}
        </Panel>
      </fieldset>
      <Loading error={error} />
      {error && <button type="button" disabled={busy} onClick={reload}>Reload saved settings and review again</button>}
    </form>
    <Panel title="Version history">
      <Loading error={history.error} />
      <p className="small muted">Rollbacks append a version. They never implicitly resume a benched strategy.</p>
      <button disabled={!editable || busy} onClick={() => void review(0)}>Review restoring installation defaults</button>
      <DataTable rows={history.data} rowKey={(row) => row.version} empty="No settings changes yet. Your first save will appear here with who changed it and why." columns={[
        { key: "version", label: "Version", render: (row) => row.version },
        { key: "when", label: "When", render: (row) => dateTime(row.created_at) },
        { key: "reason", label: "Who and why", wrap: true, render: (row) => `${row.actor}: ${row.reason}` },
        { key: "restore", label: "Restore", render: (row) => <button disabled={!editable || busy || row.version === state.version} onClick={() => void review(row.version)}>Review version {row.version}</button> },
      ]} />
    </Panel>
  </>;
}

export function PaperResetPanel() {
  const session = useSession();
  const runs = useApi<Runs>("/api/v1/paper-runs", 30_000);
  const autopilot = useApi<{ state: string }>("/api/v1/autopilot", 30_000);
  const dialog = useRef<HTMLDialogElement>(null);
  const [request, setRequest] = useState({ operation_id: "", expected_run_id: 0, label: "", reason: "" });
  const [confirmation, setConfirmation] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string>();
  const [message, setMessage] = useState<string>();
  const [completed, setCompleted] = useState(false);
  const editable = isAdmin(session?.role) && runs.data?.reset_available;
  function open() {
    const pending = runs.data?.pending;
    setRequest(pending ? { operation_id: pending.id, expected_run_id: pending.expected_run_id, label: pending.label, reason: pending.reason } : {
      operation_id: crypto.randomUUID(), expected_run_id: runs.data?.active.id ?? 0, label: "", reason: "",
    });
    setConfirmation(""); setError(undefined);
    dialog.current?.showModal();
  }
  async function reset() {
    setBusy(true); setError(undefined); setMessage(undefined);
    try {
      const result = await post<{ status: string }>("/api/v1/paper-runs/reset", { ...request, confirmation });
      if (result.status !== "completed") throw new Error("Paper reset is not confirmed complete. Refresh its status before retrying.");
      setCompleted(true);
      setMessage("Paper reset completed. History is preserved, cash is unchanged, and the new validation clock has started. Entries remain paused until you resume.");
      dialog.current?.close();
    } catch (e) { setError((e as Error).message); }
    finally { setBusy(false); runs.reload(); autopilot.reload(); }
  }
  return <Panel title="Paper runs and account reset">
    <Loading error={runs.error} />
    {runs.data && <p>Current: <strong>{runs.data.active.label}</strong> ({runs.data.active.broker ?? "paper broker not connected"}). Results from different runs are never combined.</p>}
    {(runs.data?.pending?.error || error) && <p className="error" role="alert">{error ?? runs.data?.pending?.error}</p>}
    {runs.data?.pending && <p className="note">This unfinished reset blocks new entries. Retry the same request after the account is reconciled.</p>}
    {message && <p role="status">{message}</p>}
    <button className="danger" disabled={!editable || busy || runs.loading} onClick={open}>{runs.data?.pending ? "Retry pending paper reset" : "Reset paper account"}</button>
    {(completed || autopilot.data?.state === "paused") && runs.data?.reset_available && !runs.data?.pending && canTrade(session?.role) && <button disabled={busy} onClick={async () => {
      setBusy(true); setError(undefined);
      try { await post("/api/v1/autopilot/resume", { reason: "Reviewed the new paper run and resumed its autopilot" }); setMessage("Paper autopilot resumed. The next scheduled cycle still requires risk approval."); setCompleted(false); }
      catch (e) { setError((e as Error).message); }
      finally { setBusy(false); autopilot.reload(); }
    }}>Resume paper autopilot</button>}
    <DataTable rows={runs.data?.runs} rowKey={(row) => row.id} empty="No archived runs yet. Your first completed paper reset will preserve this run here." columns={[
      { key: "label", label: "Run", wrap: true, render: (row) => `${row.id}: ${row.label}` },
      { key: "broker", label: "Broker", render: (row) => row.broker },
      { key: "ended", label: "Archived", render: (row) => row.ended_at ? dateTime(row.ended_at) : "Current" },
    ]} />
    <dialog ref={dialog} aria-labelledby="paper-reset-title" onCancel={(event) => { if (busy) event.preventDefault(); }}>
      <form className="stack" onSubmit={(event) => { event.preventDefault(); void reset(); }}>
        <h2 id="paper-reset-title">Reset this paper account?</h2>
        <p>This administrator action will:</p>
        <ul>
          <li>Cancel working paper orders and close supported whole-share long positions through the risk engine.</li>
          <li>Preserve the old run, then start a separately measured run only after a clean, flat reconciliation.</li>
          <li>Reset paper loss references and clear paper halts. It never turns off the kill switch.</li>
          <li>Keep the current cash balance and existing strategy benches. Entries stay paused.</li>
        </ul>
        <p className="note">Positions need an open market and trustworthy prices. If anything is uncertain, reset stops and can be retried without blindly resending orders.</p>
        <p className="note">A broker outage after stop cancellation can leave a position unprotected. If reset fails, review open positions and stop coverage immediately.</p>
        <label>New paper run label<input required maxLength={80} readOnly={Boolean(runs.data?.pending)} value={request.label} onChange={(e) => setRequest({ ...request, label: e.target.value })} /></label>
        <label>Reason<input required minLength={3} maxLength={500} readOnly={Boolean(runs.data?.pending)} value={request.reason} onChange={(e) => setRequest({ ...request, reason: e.target.value })} /></label>
        <label>Type RESET PAPER ACCOUNT<input autoComplete="off" value={confirmation} onChange={(e) => setConfirmation(e.target.value)} /></label>
        <Loading error={error} />
        <div className="row"><button type="button" disabled={busy} onClick={() => dialog.current?.close()}>Cancel</button><button type="submit" className="danger" disabled={busy || confirmation !== "RESET PAPER ACCOUNT"}>{busy ? "Resetting paper account..." : "Confirm paper reset"}</button></div>
      </form>
    </dialog>
  </Panel>;
}
