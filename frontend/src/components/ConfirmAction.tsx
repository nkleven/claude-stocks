"use client";

import { useRef, useState, type ReactNode } from "react";
import { Loading } from "./ui";

export function ConfirmAction({ label, phrase, children, onConfirm, disabled = false }: {
  label: string; phrase: string; children: ReactNode;
  onConfirm: (reason: string) => Promise<void>; disabled?: boolean;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const [typed, setTyped] = useState("");
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string>();
  return <>
    <button className="danger" disabled={disabled || busy} onClick={() => {
      setTyped(""); setReason(""); setError(undefined); dialog.current?.showModal();
    }}>{label}</button>
    <dialog ref={dialog} aria-label={label} onCancel={(event) => { if (busy) event.preventDefault(); }}>
      <form className="stack" onSubmit={(event) => {
        event.preventDefault();
        if (typed !== phrase || reason.trim().length < 3) return;
        setBusy(true); setError(undefined);
        void onConfirm(reason.trim()).then(() => dialog.current?.close())
          .catch((cause: unknown) => setError(cause instanceof Error ? cause.message : "The action was not confirmed. Check its current status before retrying."))
          .finally(() => setBusy(false));
      }}>
        <h2>{label}</h2>{children}
        <label>Reason<input required minLength={3} maxLength={500} value={reason} onChange={(event) => setReason(event.target.value)} disabled={busy} /></label>
        <label>Type {phrase}<input autoComplete="off" value={typed} onChange={(event) => setTyped(event.target.value)} disabled={busy} /></label>
        <Loading error={error} />
        <div className="row"><button type="button" disabled={busy} onClick={() => dialog.current?.close()}>Cancel</button>
          <button type="submit" className="danger" disabled={busy || typed !== phrase || reason.trim().length < 3}>{busy ? "Waiting for confirmation..." : "Confirm action"}</button></div>
      </form>
    </dialog>
  </>;
}
