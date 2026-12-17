"use client";

import { useEffect, useState } from "react";
import { BrokerStep, ClaudeKeyStep, NotificationStep, ProviderStep } from "@/app/setup/steps";
import { useSession } from "@/components/Shell";
import { Loading, Panel } from "@/components/ui";
import { api, isAdmin } from "@/lib/api";
import type { SetupStatus } from "@/lib/setup";

function Connections() {
  const [status, setStatus] = useState<SetupStatus>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string>();
  const [message, setMessage] = useState<string>();
  const [reason, setReason] = useState("");
  async function reload() {
    const data = await api<SetupStatus>("/api/v1/setup"); setStatus(data); return data;
  }
  useEffect(() => {
    let active = true;
    api<SetupStatus>("/api/v1/setup").then((value) => { if (active) setStatus(value); })
      .catch((cause: Error) => { if (active) setError(cause.message); });
    return () => { active = false; };
  }, []);
  async function act(task: () => Promise<void>) {
    setBusy(true); setError(undefined); setMessage(undefined);
    try { await task(); } catch (cause) { setError(cause instanceof Error ? cause.message : "The connection change was not confirmed. Reload before retrying."); }
    finally { setBusy(false); }
  }
  async function done() { await reload(); setMessage("Saved connection status reloaded. Check Autopilot and finish any requested setup review before resuming."); }
  const props = status ? { status, act, done, reload, next: done, reason: reason.trim(), standalone: true } : null;
  return <div className="stack">
    <div className="page-head"><div><h1>Connections</h1><p className="muted">Encrypted connections on this host. Existing secrets are never displayed.</p></div></div>
    <p className="note">Provider and e-mail changes load without a restart. Connecting a broker account is a separate, typed new-run action: both accounts must be flat, old records are archived and paper validation starts over. It is not a shortcut for rotating keys on an account with positions.</p>
    <Loading error={error} loading={!status && !error} />
    {error && <button disabled={busy} onClick={() => void act(async () => { await reload(); })}>Reload saved connection status</button>}
    {message && <p role="status">{message}</p>}
    <label>Reason for a connection change<input minLength={3} maxLength={500} value={reason} onChange={(event) => setReason(event.target.value)} disabled={busy} placeholder="Explain why you are replacing these settings" /></label>
    {status && !status.writable && <Panel><p>Connection changes are paper-only. This installation is read-only here.</p></Panel>}
    {props && status?.writable && <fieldset className="settings-fieldset stack" disabled={busy || reason.trim().length < 3}>
      <Panel title="Paper broker account"><BrokerStep {...props} /></Panel>
      <Panel title="Market-data providers"><ProviderStep {...props} /></Panel>
      <Panel title="Claude trader (paper only)"><ClaudeKeyStep {...props} /></Panel>
      <Panel title="E-mail delivery"><NotificationStep {...props} /></Panel>
    </fieldset>}
  </div>;
}
export default function ConnectionsPage() {
  const session = useSession();
  return isAdmin(session?.role) ? <Connections /> : <Panel title="Administrator access"><p>Only administrators can change encrypted connections. Ask yours to review the saved provider or notification connection.</p></Panel>;
}
