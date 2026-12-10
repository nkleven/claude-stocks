"use client";

import Link from "next/link";
import { useEffect, useState } from "react";
import { MfaStep } from "@/app/setup/steps";
import { Loading, Panel } from "@/components/ui";
import { api, logoutEverywhere } from "@/lib/api";
import type { SetupStatus } from "@/lib/setup";

export default function AccountSecurity() {
  const [status, setStatus] = useState<SetupStatus>();
  const [error, setError] = useState<string>();
  const [busy, setBusy] = useState(false);
  async function reload() { const data = await api<SetupStatus>("/api/v1/setup"); setStatus(data); return data; }
  useEffect(() => {
    let active = true;
    api<SetupStatus>("/api/v1/setup").then((value) => { if (active) setStatus(value); })
      .catch((cause: Error) => { if (active) setError(cause.message); });
    return () => { active = false; };
  }, []);
  async function act(task: () => Promise<void>) {
    setBusy(true); setError(undefined);
    try { await task(); } catch (cause) { setError(cause instanceof Error ? cause.message : "The account security change was not confirmed. Reload before retrying."); }
    finally { setBusy(false); }
  }
  async function done() { await reload(); }
  return <div className="stack"><div className="page-head"><h1>Account security</h1></div>
    <Panel title="Password"><Link href="/change-password">Change your password</Link><p className="note">Passwords, authenticator secrets and recovery codes are never stored in browser storage by this app.</p></Panel>
    <Panel title="Two-factor sign-in and recovery"><Loading error={error} loading={!status && !error} />
      {error && <button disabled={busy} onClick={() => void act(done)}>Reload saved status</button>}
      {status && <fieldset className="settings-fieldset" disabled={busy || !status.writable}><MfaStep status={status} act={act} reload={reload} done={done} next={done} standalone /></fieldset>}
    </Panel>
    <Panel title="Sessions"><p className="note">Sign out ends only this browser. Signing out everywhere also ends your sessions on other devices and revokes every API token issued to you.</p>
      <button disabled={busy} onClick={() => void act(async () => { await logoutEverywhere(); window.location.assign("/login"); })}>Sign out everywhere</button>
    </Panel>
  </div>;
}
