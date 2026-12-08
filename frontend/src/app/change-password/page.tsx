"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useState, type FormEvent } from "react";
import { useSession } from "@/components/Shell";
import { changePassword, logout } from "@/lib/api";

const MIN_LENGTH = 12;

export default function ChangePasswordPage() {
  const router = useRouter();
  const session = useSession();
  const [error, setError] = useState<string>();
  const [busy, setBusy] = useState(false);
  const required = Boolean(session?.mustChangePassword);

  async function submit(e: FormEvent<HTMLFormElement>) {
    e.preventDefault();
    const f = new FormData(e.currentTarget);
    const current = String(f.get("current"));
    const next = String(f.get("new"));
    if (next !== String(f.get("confirm"))) {
      setError("the new passwords do not match");
      return;
    }
    if (next.length < MIN_LENGTH) {
      setError(`the new password needs at least ${MIN_LENGTH} characters`);
      return;
    }
    setBusy(true);
    setError(undefined);
    try {
      await changePassword(current, next);
      // A full load so the shell picks up the new session.
      window.location.assign("/");
    } catch (err) {
      setError((err as Error).message);
      setBusy(false);
    }
  }

  return (
    <div className="panel" style={{ maxWidth: 400, margin: "10vh auto" }}>
      <h1>{required ? "Choose a new password" : "Change password"}</h1>
      {required ? (
        <p className="muted small">
          You signed in with a default or one-time password. Choose your own before continuing.
        </p>
      ) : null}
      <p className="muted small">
        At least {MIN_LENGTH} characters, with at least three of: lowercase, uppercase, digit, symbol.
        Other sessions of <strong>{session?.username}</strong> are signed out.
      </p>
      <form onSubmit={submit} className="stack">
        <input type="text" name="username" autoComplete="username" value={session?.username ?? ""} readOnly hidden />
        <div>
          <label htmlFor="current">Current password</label>
          <input id="current" name="current" type="password" autoComplete="current-password" required style={{ width: "100%" }} />
        </div>
        <div>
          <label htmlFor="new">New password</label>
          <input id="new" name="new" type="password" autoComplete="new-password" required minLength={MIN_LENGTH} style={{ width: "100%" }} />
        </div>
        <div>
          <label htmlFor="confirm">Confirm new password</label>
          <input id="confirm" name="confirm" type="password" autoComplete="new-password" required minLength={MIN_LENGTH} style={{ width: "100%" }} />
        </div>
        {error && <p className="error" role="alert">{error}</p>}
        <button className="primary" type="submit" disabled={busy}>{busy ? "Saving…" : "Change password"}</button>
        {required ? (
          <button type="button" disabled={busy} onClick={async () => {
            setBusy(true); setError(undefined);
            try { await logout(); router.replace("/login"); }
            catch (e) { setError((e as Error).message); }
            finally { setBusy(false); }
          }}>
            Sign out
          </button>
        ) : (
          <Link href="/" className="small">Back to the dashboard</Link>
        )}
      </form>
    </div>
  );
}
