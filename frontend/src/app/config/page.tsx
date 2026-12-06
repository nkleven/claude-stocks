"use client";

import { useSession } from "@/components/Shell";
import { Badge, Loading, Panel } from "@/components/ui";
import { isAdmin, post } from "@/lib/api";
import { dateTime } from "@/lib/format";
import type { Notification } from "@/lib/types";
import { useApi } from "@/lib/useApi";
import { useState } from "react";

interface SystemStatus {
  app: string;
  version: string;
  environment: string;
  server_time: string;
  trading_mode: string;
  live_trading_enabled: boolean;
  trading_config: { path: string; sha256: string };
  database: unknown;
  cache: unknown;
  providers: unknown;
}
interface NotifyStatus {
  enabled: boolean;
  channels: string[];
  email_configured: boolean;
  min_severity: string;
  disabled_kinds: string[];
  dedup_minutes: number;
  max_per_hour: number;
  circuit: string;
}
interface LiveStatus { live_orders_allowed: boolean; blocking: string[]; track_record: Record<string, unknown>; settings_gate: Record<string, unknown> }

function TestEmail() {
  const session = useSession();
  const [out, setOut] = useState<string>();
  const [busy, setBusy] = useState(false);
  if (!isAdmin(session?.role)) return null;
  return (
    <div className="row">
      <button disabled={busy} onClick={async () => {
        setBusy(true);
        try {
          const n = await post<Notification>("/api/v1/notifications/test");
          setOut(n.status === "sent" ? `Sent via ${n.channels.join(", ")}.` : `Not sent: ${n.status}${n.reason ? ` (${n.reason})` : ""}.`);
        } catch (e) {
          setOut((e as Error).message);
        } finally {
          setBusy(false);
        }
      }}>Send a test notification</button>
      {out && <span className="small" role="status">{out}</span>}
    </div>
  );
}

export default function Config() {
  const sys = useApi<SystemStatus>("/api/v1/system/status", 60_000);
  const cfg = useApi<{ sha256: string; config: unknown }>("/api/v1/system/config");
  const notify = useApi<NotifyStatus>("/api/v1/notifications/status", 60_000);
  const live = useApi<LiveStatus>("/api/v1/trading/live/status", 60_000);
  const s = sys.data;
  const n = notify.data;
  return (
    <div className="stack">
      <div className="page-head"><h1>Configuration</h1></div>
      <p className="note">Read-only. Settings come from environment variables and config/trading.yaml and change only with an edit and a restart. Live trading is never switched on from this dashboard.</p>
      <div className="grid cols-2">
        <Panel title="System">
          <Loading error={sys.error} loading={sys.loading && !s} />
          {s && (
            <table><tbody>
              <tr><th scope="row">Version</th><td>{s.app} {s.version} ({s.environment})</td></tr>
              <tr><th scope="row">Server time</th><td>{dateTime(s.server_time)}</td></tr>
              <tr><th scope="row">Trading mode</th><td>{s.trading_mode === "live" ? <Badge tone="critical">live</Badge> : <Badge tone="good">{s.trading_mode}</Badge>}</td></tr>
              <tr><th scope="row">Live trading setting</th><td>{s.live_trading_enabled ? <Badge tone="critical">enabled</Badge> : <Badge tone="good">disabled</Badge>}</td></tr>
              <tr><th scope="row">Trading config</th><td className="mono">{s.trading_config.path} · {s.trading_config.sha256.slice(0, 12)}</td></tr>
            </tbody></table>
          )}
          {s && <details><summary>Dependencies</summary><pre>{JSON.stringify({ database: s.database, cache: s.cache, providers: s.providers }, null, 2)}</pre></details>}
        </Panel>
        <Panel title="Notifications">
          <Loading error={notify.error} />
          {n && (
            <table><tbody>
              <tr><th scope="row">Enabled</th><td>{n.enabled ? "yes" : "no"}</td></tr>
              <tr><th scope="row">E-mail</th><td>{n.email_configured ? <Badge tone="good">configured</Badge> : <Badge tone="warning">not configured (log only)</Badge>}</td></tr>
              <tr><th scope="row">Minimum severity</th><td>{n.min_severity}</td></tr>
              <tr><th scope="row">Disabled kinds</th><td>{n.disabled_kinds.join(", ") || "none"}</td></tr>
              <tr><th scope="row">Duplicate window</th><td>{n.dedup_minutes} min</td></tr>
              <tr><th scope="row">Rate limit</th><td>{n.max_per_hour}/hour (critical exempt)</td></tr>
              <tr><th scope="row">Delivery circuit</th><td>{n.circuit === "closed" ? <Badge tone="good">closed</Badge> : <Badge tone="critical">{n.circuit}</Badge>}</td></tr>
            </tbody></table>
          )}
          <TestEmail />
        </Panel>
        <Panel title="Live-trading gate">
          <Loading error={live.error} />
          {live.data && (
            <>
              <p>{live.data.live_orders_allowed ? <Badge tone="critical">Live orders allowed</Badge> : <Badge tone="good">Live orders blocked</Badge>}</p>
              {live.data.blocking.length > 0 && <ul>{live.data.blocking.map((b) => <li key={b}>{b}</li>)}</ul>}
              <details><summary>Paper track record</summary><pre>{JSON.stringify(live.data.track_record, null, 2)}</pre></details>
              <p className="muted small">Authorization is done by an administrator with the CLI or API, and live orders also need the live settings at startup.</p>
            </>
          )}
        </Panel>
        <Panel title="Trading config">
          <Loading error={cfg.error} />
          {cfg.data && <pre>{JSON.stringify(cfg.data.config, null, 2)}</pre>}
        </Panel>
      </div>
    </div>
  );
}
