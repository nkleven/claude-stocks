"use client";

import { RecordFacts, type Json } from "@/components/RecordFacts";
import { Term } from "@/components/Term";
import { Badge, DataTable, Loading, Panel, Tile } from "@/components/ui";
import { dateTime, num, pct, sessionDate } from "@/lib/format";
import { useApi } from "@/lib/useApi";

interface Regime {
  regime: string; score: number | null; as_of: string; session_date?: string;
  components: Record<string, Json>; reasons: string[]; synthetic_data: boolean;
  policy: { allow_new_entries: boolean; exposure_multiplier: number; exit_positions: boolean };
}
interface CurrentRegime extends Regime {
  policy_enabled: boolean;
  effective_policy: Regime["policy"];
}
export default function RegimePage() {
  const q = useApi<CurrentRegime>("/api/v1/regime/current", 60_000);
  const history = useApi<Regime[]>("/api/v1/regime/history?limit=100", 60_000);
  const d = q.data;
  return <div className="stack">
    <div className="page-head"><h1><Term name="regime" /></h1><span className="muted">Computed {dateTime(d?.as_of)}</span></div>
    <Loading error={q.error} loading={q.loading && !d} />
    {d && <>
      <div className="grid tiles">
        <Tile label="Current label" value={d.regime.replaceAll("_", " ")} sub={`Composite score ${num(d.score, 3)}`} />
        <Tile label="Effective regime entry policy" value={<Badge tone={d.effective_policy.allow_new_entries ? "good" : "warning"}>{d.effective_policy.allow_new_entries ? "may consider entries" : "entries blocked"}</Badge>} />
        <Tile label={<Term name="exposure">Exposure multiplier</Term>} value={pct(d.effective_policy.exposure_multiplier)} sub="A fraction of the existing ceiling, never permission to exceed it" />
      </div>
      <p className="note">This is only the regime policy. Setup, pauses, broker health and every independent risk check still apply. {d.synthetic_data ? "These inputs include synthetic test data, not market evidence." : "Missing inputs can produce an unknown label; the system does not guess."}</p>
      {!d.policy_enabled && <p className="note">The installation has disabled the regime gate. The descriptive label below is still computed, but its classification rule does not block entries or reduce exposure. All other risk gates remain active.</p>}
      <Panel title="Why this label"><ul>{d.reasons.map((reason, index) => <li key={index}>{reason}</li>)}</ul><RecordFacts value={d.components} /></Panel>
    </>}
    <Panel title="Recorded history"><Loading error={history.error} />
      <DataTable rows={history.data} rowKey={(row) => row.session_date ?? row.as_of} empty="No recorded regime history yet. The scheduled post-close analysis records it after fresh market data is available." columns={[
        { key: "session", label: "Session", render: (row) => sessionDate(row.session_date) },
        { key: "regime", label: "Label", render: (row) => row.regime.replaceAll("_", " ") },
        { key: "score", label: "Score", num: true, render: (row) => num(row.score, 3) },
        { key: "entries", label: "Recorded classification rule", render: (row) => row.policy.allow_new_entries ? "May consider" : "Blocked" },
        { key: "exposure", label: "Recorded rule multiplier", render: (row) => pct(row.policy.exposure_multiplier) },
        { key: "reasons", label: "Why", wrap: true, render: (row) => row.reasons.join("; ") },
      ]} />
    </Panel>
  </div>;
}
