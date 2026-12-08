"use client";

import { useState } from "react";
import { ConfirmAction } from "./ConfirmAction";
import { Loading } from "./ui";
import { post } from "@/lib/api";
import { useApi } from "@/lib/useApi";
import type { Notification } from "@/lib/types";

interface Status { version: number; configured: boolean; format: string | null }
export function WebhookSettings({ reason, disabled = false, onSaved }: {
  reason: string; disabled?: boolean; onSaved?: () => Promise<unknown>;
}) {
  const q = useApi<Status>("/api/v1/notifications/webhook");
  const [format, setFormat] = useState("generic");
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState<string>();
  const [error, setError] = useState<string>();
  async function act(task: () => Promise<void>) {
    setBusy(true); setError(undefined); setMessage(undefined);
    try { await task(); } catch (cause) { setError(cause instanceof Error ? cause.message : "The webhook change was not confirmed. Reload its status before retrying."); }
    finally { setBusy(false); }
  }
  async function saved() { q.reload(); await onSaved?.(); }
  return <div className="stack">
    <p>Connect Slack, Discord, an ntfy topic, Pushover or a generic JSON receiver. Only public HTTPS destinations on port 443 are allowed. Redirects and private-network addresses are refused. URLs and credentials stay encrypted and are never displayed again.</p>
    <Loading loading={q.loading} error={q.error ?? error} />
    <p>Saved webhook: {q.data?.configured ? `${q.data.format} configured` : "not configured"}.</p>
    <form className="stack" onSubmit={(event) => {
      event.preventDefault();
      const form = event.currentTarget;
      const data = new FormData(form);
      void act(async () => {
        await post("/api/v1/notifications/webhook", {
          expected_version: q.data?.version, reason, format,
          ...Object.fromEntries(["url", "authorization", "token", "user"].map((key) => [key, String(data.get(key) ?? "").trim()])),
        });
        form.reset(); await saved(); setMessage("Encrypted webhook saved. Send a test; saving alone does not verify delivery. Settings controls which events reach each channel.");
      });
    }}>
      <fieldset className="settings-fieldset stack" disabled={disabled || busy || q.loading || !q.data || reason.trim().length < 3}>
        <label>Webhook format<select value={format} onChange={(event) => setFormat(event.target.value)}><option value="generic">Generic JSON</option><option value="slack">Slack incoming webhook</option><option value="discord">Discord incoming webhook</option><option value="ntfy">ntfy topic (plain text)</option><option value="pushover">Pushover</option></select></label>
        <label>Webhook URL (secret)<input type="password" name="url" required maxLength={2048} autoComplete="new-password" placeholder={format === "pushover" ? "https://api.pushover.net/1/messages.json" : "https://..."} /></label>
        <label>Authorization header (optional, include Bearer or Basic if needed)<input type="password" name="authorization" maxLength={4096} autoComplete="new-password" /></label>
        {format === "pushover" && <><label>Pushover application token<input type="password" name="token" required maxLength={4096} autoComplete="new-password" /></label><label>Pushover user key<input type="password" name="user" required maxLength={4096} autoComplete="new-password" /></label></>}
        <button type="submit">Save encrypted webhook</button>
      </fieldset>
    </form>
    <div className="row">
      <button disabled={disabled || busy || q.loading || !q.data?.configured} onClick={() => void act(async () => {
        const result = await post<Notification>("/api/v1/notifications/test");
        if (!result.channels.includes("webhook")) throw new Error(`Webhook test was not accepted: ${result.reason ?? result.status}. Check the saved destination and network access.`);
        setMessage(`Webhook accepted the test. Check the destination.${result.reason ? ` Other delivery issue: ${result.reason}` : ""}`);
      })}>Send test webhook</button>
      <ConfirmAction label="Remove webhook" phrase="REMOVE WEBHOOK" disabled={disabled || busy || q.loading || !q.data?.configured} onConfirm={async (reason) => {
        await post("/api/v1/notifications/webhook", { expected_version: q.data?.version, reason, clear: true });
        await saved(); setMessage("Webhook removed. Events remain stored; only other configured channels can deliver them.");
      }}><p>This deletes the encrypted webhook connection. No more messages will reach it; routing settings and past notification records remain.</p></ConfirmAction>
    </div>
    {message && <p role="status">{message}</p>}
  </div>;
}
