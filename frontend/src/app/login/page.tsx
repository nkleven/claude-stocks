"use client";

import { useRouter } from "next/navigation";
import { useState, type FormEvent } from "react";
import { isAdmin, login } from "@/lib/api";

export default function LoginPage() {
  const router = useRouter();
  const [error, setError] = useState<string>();
  const [busy, setBusy] = useState(false);

  async function submit(e: FormEvent<HTMLFormElement>) {
    e.preventDefault();
    const f = new FormData(e.currentTarget);
    setBusy(true);
    setError(undefined);
    try {
      const s = await login(String(f.get("username")), String(f.get("password")), String(f.get("code") ?? ""));
      router.replace(s.mustChangePassword ? (isAdmin(s.role) ? "/setup" : "/change-password") : "/");
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="panel" style={{ maxWidth: 360, margin: "10vh auto" }}>
      <h1>ATS dashboard</h1>
      <p className="muted small">Sign in with an account created by an administrator. On a new install, use the default administrator from <code>docs/SETUP.md</code>; you will be asked to choose a new password.</p>
      <form onSubmit={submit} className="stack">
        <div>
          <label htmlFor="username">Username</label>
          <input id="username" name="username" autoComplete="username" required style={{ width: "100%" }} />
        </div>
        <div>
          <label htmlFor="password">Password</label>
          <input id="password" name="password" type="password" autoComplete="current-password" required style={{ width: "100%" }} />
        </div>
        <div>
          <label htmlFor="code">Authenticator or recovery code (if enabled)</label>
          <input id="code" name="code" autoComplete="one-time-code" maxLength={64} style={{ width: "100%" }} />
        </div>
        {error && <p className="error" role="alert">{error}</p>}
        <button className="primary" type="submit" disabled={busy}>{busy ? "Signing in…" : "Sign in"}</button>
      </form>
    </div>
  );
}
