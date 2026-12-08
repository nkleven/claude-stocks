"use client";

import { useState } from "react";
import { post } from "@/lib/api";
import { useApi } from "@/lib/useApi";
import type { Model } from "@/lib/types";
import { Loading, Panel } from "./ui";
import { RecordFacts, type Json } from "./RecordFacts";

interface Detail extends Model {
  replaces_id: number | null;
  validation: Json;
  evaluation: Json;
  comparisons: Json[];
  events: Json[];
}

export function ModelReview({ model, editable, reload }: {
  model: Model; editable: boolean; reload: () => void;
}) {
  const detail = useApi<Detail>(`/api/v1/ai/models/${model.id}`, 30_000);
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState<string>();
  const [error, setError] = useState<string>();
  async function act(action: "approve" | "promote" | "compare" | "rollback") {
    setBusy(true); setError(undefined); setMessage(undefined);
    try {
      if (action === "rollback") {
        await post(`/api/v1/ai/paper/families/${encodeURIComponent(model.name)}/rollback`, {
          expected_model_id: model.id, reason: "Administrator requested one-click paper champion rollback", confirm: true,
        });
      } else {
        await post(`/api/v1/ai/paper/models/${model.id}/${action}`, action === "compare" ? undefined : { reason, confirm: true });
      }
      setMessage(action === "compare" ? "Comparison queued. Results refresh automatically; promotion is refused until a completed comparison beats the current champion." : "Model registry updated. Risk limits and order approval rules are unchanged.");
      detail.reload(); reload();
    } catch (e) { setError((e as Error).message); }
    finally { setBusy(false); }
  }
  const current = detail.data;
  return <Panel title={`Review ${model.name} v${model.version}`}>
    <Loading loading={detail.loading && !current} error={detail.error} />
    {error && <p className="error" role="alert">{error}</p>}
    {message && <p role="status">{message}</p>}
    {current && <>
      <p>Status: <strong>{current.status}</strong>. {current.synthetic_data ? "Synthetic evidence: not a market result." : "Stored market-data evidence, not proof of future profitability."}</p>
      <details><summary>Validation checks and out-of-sample results</summary><RecordFacts value={{ validation: current.validation, evaluation: current.evaluation, comparisons: current.comparisons }} /></details>
      <details><summary>Model decision history</summary><RecordFacts value={current.events} /></details>
      {editable && <fieldset disabled={busy || !!detail.error || detail.loading}>
        <legend>Administrator paper controls</legend>
        <p>These controls change the advisory model, never trading authority. Establishing the first champion requires human review; automatic promotion cannot do that.</p>
        <label>Reason for model decision<input minLength={3} maxLength={500} value={reason} onChange={(e) => setReason(e.target.value)} /></label>
        <div className="row">
          <button type="button" onClick={() => void act("compare")}>Recompare against current champion</button>
          {current.status === "candidate" && <button type="button" disabled={reason.trim().length < 3 || !current.validation_passed} onClick={() => void act("approve")}>Approve validated challenger</button>}
          {current.status === "approved" && <button type="button" disabled={reason.trim().length < 3} onClick={() => void act("promote")}>Promote approved challenger</button>}
          {current.status === "production" && current.replaces_id !== null && <button type="button" onClick={() => void act("rollback")}>Restore previous paper champion</button>}
        </div>
      </fieldset>}
    </>}
  </Panel>;
}
