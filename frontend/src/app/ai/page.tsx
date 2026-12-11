"use client";

import { Badge, DataTable, Loading, Panel } from "@/components/ui";
import { api } from "@/lib/api";
import { dateTime, num, pct } from "@/lib/format";
import type { Model } from "@/lib/types";
import { useApi } from "@/lib/useApi";
import { useState, type FormEvent } from "react";
import { ModelReview } from "@/components/ModelReview";
import { ClaudeTraderPanel } from "@/components/ClaudeTraderPanel";
import { useSession } from "@/components/Shell";
import { isAdmin } from "@/lib/api";
import type { SettingsState } from "@/app/config/PaperSettings";

interface Prediction {
  symbol: string;
  as_of: string;
  bar_ts: string;
  model: Record<string, unknown>;
  target: string;
  horizon: number;
  meaning: string;
  calibrated: boolean | null;
  probability?: number | null;
  score?: number | null;
  value?: number | null;
  interval_80?: number[] | null;
  stale: boolean;
  explanation: Record<string, unknown>;
  warnings: string[];
  disclaimer: string;
}
interface Sentiment { symbol: string; news: Record<string, unknown>; articles: unknown[]; events: unknown[]; note: string }
interface Event { id: number; symbol: string; event_type: string; direction: number; title: string; occurred_at: string; confidence: number; source: string }

const modelColumns = [
  { key: "n", label: "Model", render: (x: Model) => <strong>{x.name} v{x.version}</strong> },
  { key: "st", label: "Status", render: (x: Model) => x.status },
  { key: "t", label: "Target", render: (x: Model) => `${x.target} (${x.horizon} bars)` },
  { key: "a", label: "Algorithm", render: (x: Model) => x.algorithm },
  { key: "sk", label: "Skill", num: true, render: (x: Model) => x.skill === null ? "—" : `${num(x.skill, 3)} ${x.primary_metric ?? ""}` },
  { key: "v", label: "Validation", render: (x: Model) => x.validation_passed ? <Badge tone="good">passed</Badge> : <Badge tone="warning">not passed</Badge> },
  { key: "d", label: "Data", render: (x: Model) => x.synthetic_data ? <Badge tone="warning">synthetic</Badge> : "market" },
  { key: "tr", label: "Trained as of", render: (x: Model) => dateTime(x.trained_as_of) },
];

function Lookup() {
  const production = useApi<Model[]>("/api/v1/ai/models/production");
  const [pred, setPred] = useState<Prediction>();
  const [sent, setSent] = useState<Sentiment>();
  const [error, setError] = useState<string>();
  const [busy, setBusy] = useState(false);

  async function submit(e: FormEvent<HTMLFormElement>) {
    e.preventDefault();
    const f = new FormData(e.currentTarget);
    const symbol = String(f.get("symbol")).trim().toUpperCase();
    const name = String(f.get("model"));
    if (!/^[A-Z.\-]{1,10}$/.test(symbol)) return setError("enter a ticker symbol");
    setBusy(true);
    setError(undefined);
    setPred(undefined);
    setSent(undefined);
    const enc = encodeURIComponent(symbol);
    const [p, s] = await Promise.allSettled([
      name ? api<Prediction>(`/api/v1/ai/predict/${enc}?name=${encodeURIComponent(name)}`) : Promise.reject(new Error("no production model")),
      api<Sentiment>(`/api/v1/ai/sentiment/${enc}`),
    ]);
    if (p.status === "fulfilled") setPred(p.value);
    if (s.status === "fulfilled") setSent(s.value);
    const errs = [p, s].filter((r) => r.status === "rejected").map((r) => (r as PromiseRejectedResult).reason.message);
    if (errs.length) setError(errs.join("; "));
    setBusy(false);
  }

  const families = [...new Set((production.data ?? []).map((m) => m.name))];
  return (
    <Panel title="Symbol analysis">
      <form className="row" onSubmit={submit}>
        <div><label htmlFor="symbol">Symbol</label><input id="symbol" name="symbol" placeholder="AAPL" maxLength={10} required /></div>
        <div>
          <label htmlFor="model">Production model</label>
          <select id="model" name="model">
            {families.length === 0 && <option value="">none promoted</option>}
            {families.map((n) => <option key={n}>{n}</option>)}
          </select>
        </div>
        <button className="primary" disabled={busy}>{busy ? "Analyzing…" : "Analyze"}</button>
      </form>
      {error && <p className="error" role="alert">{error}</p>}
      {pred && (
        <div className="stack" style={{ marginTop: 12 }}>
          <div className="grid tiles">
            {pred.probability != null && <div className="tile"><div className="label">Probability</div><div className="value">{pct(pred.probability, 1)}</div><div className="sub">{pred.calibrated ? "calibrated" : "not calibrated"}</div></div>}
            {pred.score != null && <div className="tile"><div className="label">Score</div><div className="value">{num(pred.score, 3)}</div></div>}
            {pred.value != null && <div className="tile"><div className="label">Estimate</div><div className="value">{num(pred.value, 4)}</div><div className="sub">{pred.interval_80 ? `80% interval ${num(pred.interval_80[0], 4)} to ${num(pred.interval_80[1], 4)}` : ""}</div></div>}
            <div className="tile"><div className="label">Latest bar</div><div className="value" style={{ fontSize: 16 }}>{dateTime(pred.bar_ts)}</div><div className="sub">{pred.stale ? "STALE data" : "fresh"}</div></div>
          </div>
          <p><strong>Meaning:</strong> {pred.meaning}</p>
          {pred.warnings.length > 0 && <ul>{pred.warnings.map((w) => <li key={w}><Badge tone="warning">warning</Badge> {w}</li>)}</ul>}
          <details><summary>Explanation (feature contributions)</summary><pre>{JSON.stringify(pred.explanation, null, 2)}</pre></details>
          <p className="note">{pred.disclaimer}</p>
        </div>
      )}
      {sent && (
        <div style={{ marginTop: 12 }}>
          <h2>News sentiment</h2>
          <pre>{JSON.stringify(sent.news, null, 2)}</pre>
          <p className="muted small">{sent.articles.length} articles, {sent.events.length} detected events. {sent.note}</p>
        </div>
      )}
    </Panel>
  );
}

export default function AiAnalysis() {
  const models = useApi<Model[]>("/api/v1/ai/models?limit=100");
  const settings = useApi<SettingsState>("/api/v1/settings");
  const session = useSession();
  const [selected, setSelected] = useState<Model>();
  const events = useApi<Event[]>("/api/v1/ai/events?limit=50", 120_000);
  return (
    <div className="stack">
      <div className="page-head"><h1>AI analysis</h1></div>
      <p className="note">Models give probabilities and estimates with known error; they never place orders or change risk limits. Every model-driven trade still passes the deterministic risk engine.</p>
      <Panel title="Paper model lifecycle">
        <Loading error={settings.error} loading={settings.loading && !settings.data} />
        {settings.data && <p>Weekly research: <strong>{settings.data.config.ai.weekly_maintenance_enabled ? "enabled" : "off"}</strong>. Automatic paper promotion: <strong>{settings.data.config.ai.auto_promote_in_paper ? "opted in" : "off"}</strong>. Both are off by default. Change them in <a href="/config">reviewed settings</a>.</p>}
        <p>New suite models are challengers. Automatic promotion requires real data, better out-of-sample calibration and Brier score, an established champion with enough monitoring observations, and no drift alert. Regression challengers need human review. Job results and refusal reasons appear in System health and the audit log.</p>
      </Panel>
      <ClaudeTraderPanel />
      <Lookup />
      <Panel title="Models">
        <Loading error={models.error} loading={models.loading && !models.data} />
        <DataTable rows={models.data} rowKey={(x) => x.id} empty="No challengers yet. Optional weekly paper research, enabled in Settings, trains the suite after the first session's ingestion and reports each week." columns={[...modelColumns, { key: "review", label: "Evidence", render: (model: Model) => <button type="button" onClick={() => setSelected(model)}>Review {model.name} v{model.version}</button> }]} />
      </Panel>
      {selected && <ModelReview key={selected.id} model={selected} editable={!!settings.data?.writable && !settings.error && isAdmin(session?.role)} reload={models.reload} />}
      <Panel title="Detected events">
        <Loading error={events.error} />
        <DataTable rows={events.data} rowKey={(x) => x.id} empty="No events detected." columns={[
          { key: "t", label: "Occurred", render: (x) => dateTime(x.occurred_at) },
          { key: "s", label: "Symbol", render: (x) => <strong>{x.symbol}</strong> },
          { key: "k", label: "Event", render: (x) => x.event_type.replaceAll("_", " ") },
          { key: "d", label: "Direction", render: (x) => x.direction > 0 ? "▲ positive" : x.direction < 0 ? "▼ negative" : "neutral" },
          { key: "c", label: "Confidence", num: true, render: (x) => pct(x.confidence, 0) },
          { key: "ti", label: "Title", wrap: true, render: (x) => x.title },
          { key: "src", label: "Source", render: (x) => x.source },
        ]} />
      </Panel>
    </div>
  );
}
