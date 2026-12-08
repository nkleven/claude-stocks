"use client";

import { useState } from "react";
import { useSession } from "@/components/Shell";
import { Loading, Panel } from "@/components/ui";
import { isAdmin, post } from "@/lib/api";
import type { Notification } from "@/lib/types";
import { useApi } from "@/lib/useApi";
import { PaperResetPanel, SettingsEditor, type Profile, type SettingsState } from "./PaperSettings";

export default function Config() {
  const session = useSession();
  const settings = useApi<SettingsState>("/api/v1/settings");
  const profiles = useApi<Profile[]>("/api/v1/settings/profiles");
  const [message, setMessage] = useState<string>();
  const [testing, setTesting] = useState(false);
  const [testError, setTestError] = useState<string>();
  const [testResult, setTestResult] = useState<string>();
  const state = settings.data;
  return <div className="stack">
    <div className="page-head"><div><h1>Paper settings</h1><p className="muted">Choose your limits. Review the difference. Keep the evidence.</p></div>
      {state && <span className="small mono">Version {state.version} · configuration {state.config_sha256.slice(0, 12)}</span>}
    </div>
    <p className="note">Changes apply at the next worker tick without a restart. Every save is versioned and audited. Existing work keeps its configuration hash; sealed risk approvals are always required. This screen never enables live trading.</p>
    <Loading error={settings.error ?? profiles.error} loading={settings.loading && !state} />
    {message && <p role="status">{message}</p>}
    {state && <SettingsEditor key={`${state.version}-${state.config_sha256}`} state={state} profiles={profiles.data ?? []}
      reload={settings.reload} saved={(text) => { setMessage(text); settings.reload(); }} />}
    <Panel title="Test notification delivery">
      <p className="muted">Send a test through the configured notification channels. A stored or skipped message is not a successful delivery.</p>
      <button disabled={!state?.writable || !isAdmin(session?.role) || testing} onClick={async () => {
        setTesting(true); setTestError(undefined); setTestResult(undefined);
        try {
          const result = await post<Notification>("/api/v1/notifications/test");
          setTestResult(result.status === "sent" ? `Accepted through ${result.channels.join(", ")}.${result.reason ? ` Delivery issue: ${result.reason}` : ""}` : `Not delivered: ${result.status}${result.reason ? ` (${result.reason})` : ""}. Check notification connection settings.`);
        } catch (e) { setTestError((e as Error).message); }
        finally { setTesting(false); }
      }}>Send test notification</button>
      {testResult && <p role="status">{testResult}</p>}
      <Loading error={testError} />
    </Panel>
    <PaperResetPanel />
  </div>;
}
