"use client";

import { useState } from "react";
import { ConfirmAction } from "@/components/ConfirmAction";
import { useSession } from "@/components/Shell";
import { DataTable, Loading, Panel, StatusBadge } from "@/components/ui";
import { isAdmin, post } from "@/lib/api";
import { dateTime } from "@/lib/format";
import { useApi } from "@/lib/useApi";

interface User {
  username: string; role: "admin" | "trader" | "viewer"; is_active: boolean;
  failed_login_count: number; mfa_enabled: boolean; must_change_password: boolean; last_login_at: string | null;
}
function RoleControl({ user, disabled, reload }: { user: User; disabled: boolean; reload: () => void }) {
  const [role, setRole] = useState(user.role);
  return <div className="row">
    <label>New role for {user.username}<select value={role} disabled={disabled} onChange={(event) => {
      const value = event.target.value; if (value === "admin" || value === "trader" || value === "viewer") setRole(value);
    }}><option value="viewer">Viewer</option><option value="trader">Trader</option><option value="admin">Administrator</option></select></label>
    <ConfirmAction label={`Change ${user.username}'s role`} phrase="CHANGE USER ROLE" disabled={disabled || role === user.role} onConfirm={async (reason) => {
      await post(`/api/v1/users/${encodeURIComponent(user.username)}/role`, { role, reason }); reload();
    }}><p>This changes {user.username} from {user.role} to {role} and signs out all of that user&apos;s existing sessions. At least one active administrator must remain.</p></ConfirmAction>
  </div>;
}
function Unlock({ user, disabled, reload }: { user: User; disabled: boolean; reload: () => void }) {
  const [error, setError] = useState<string>();
  const [message, setMessage] = useState<string>();
  const [busy, setBusy] = useState(false);
  return <details><summary>Unlock {user.username}</summary><form className="stack" onSubmit={(event) => {
    event.preventDefault(); const f = new FormData(event.currentTarget);
    setBusy(true); setError(undefined); setMessage(undefined);
    void post(`/api/v1/users/${encodeURIComponent(user.username)}/unlock`, { reason: String(f.get("reason")).trim() })
      .then(() => { reload(); setMessage("Sign-in lock cleared. This does not reset the password or MFA."); }).catch((cause: Error) => setError(cause.message)).finally(() => setBusy(false));
  }}><label>Reason for unlocking {user.username}<input name="reason" required minLength={3} maxLength={500} disabled={disabled || busy} /></label><button disabled={disabled || busy}>Confirm unlock</button><Loading error={error} />{message && <p role="status">{message}</p>}</form></details>;
}
function Users() {
  const session = useSession();
  const users = useApi<User[]>("/api/v1/users");
  const system = useApi<{ trading_mode: string }>("/api/v1/system/status");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string>();
  const [message, setMessage] = useState<string>();
  const writable = system.data?.trading_mode === "paper";
  return <div className="stack">
    <div className="page-head"><h1>Users</h1><p className="muted">Administrator actions are recorded with who changed what and why.</p></div>
    <Loading error={users.error ?? system.error ?? error} loading={users.loading && !users.data} />
    {message && <p role="status">{message}</p>}
    <Panel title="Invite a user">
      <p className="note">Viewer: read-only. Trader: pause/resume and emergency stop. Administrator: settings, users and reviewed recovery. Hand over the one-time password securely; the person must replace it at first sign-in.</p>
      <form className="row" onSubmit={(event) => {
        event.preventDefault(); const form = event.currentTarget; const f = new FormData(form);
        setBusy(true); setError(undefined); setMessage(undefined);
        void post("/api/v1/users", { username: String(f.get("username")), password: String(f.get("password")), role: String(f.get("role")), reason: String(f.get("reason")).trim(), must_change_password: true })
          .then(() => { form.reset(); users.reload(); setMessage("User created. Share the one-time password privately; it is not shown again here."); })
          .catch((cause: Error) => setError(cause.message)).finally(() => setBusy(false));
      }}>
        <label>Username<input name="username" required minLength={3} maxLength={64} pattern={"[a-zA-Z0-9_.\\-]+"} autoComplete="off" disabled={!writable || busy} /></label>
        <label>One-time password<input name="password" type="password" required minLength={12} maxLength={256} autoComplete="new-password" disabled={!writable || busy} /></label>
        <label>Role<select name="role" disabled={!writable || busy}><option value="viewer">Viewer</option><option value="trader">Trader</option><option value="admin">Administrator</option></select></label>
        <label>Reason for invitation<input name="reason" required minLength={3} maxLength={500} disabled={!writable || busy} /></label>
        <button className="primary" disabled={!writable || busy}>Create user</button>
      </form>
    </Panel>
    <Panel title="Existing users"><DataTable rows={users.data} rowKey={(row) => row.username} empty="No users returned. Reload this page and check administrator access." columns={[
      { key: "username", label: "Username", render: (row) => <strong>{row.username}</strong> },
      { key: "role", label: "Role", render: (row) => row.role },
      { key: "active", label: "Access", render: (row) => <StatusBadge status={!row.is_active ? "inactive" : row.failed_login_count >= 10 ? "locked" : "active"} /> },
      { key: "mfa", label: "Two-factor sign-in", render: (row) => row.mfa_enabled ? "Enabled" : "Not enrolled" },
      { key: "login", label: "Last sign-in", render: (row) => dateTime(row.last_login_at) },
      { key: "rolechange", label: "Change role", wrap: true, render: (row) => row.username === session?.username ? "Ask another administrator to change your role." : <RoleControl key={`${row.username}-${row.role}`} user={row} disabled={!writable} reload={users.reload} /> },
      { key: "unlock", label: "Unlock", wrap: true, render: (row) => <Unlock user={row} disabled={!writable} reload={users.reload} /> },
    ]} /></Panel>
  </div>;
}
export default function UsersPage() {
  const session = useSession();
  return isAdmin(session?.role) ? <Users /> : <Panel title="Administrator access"><p>Only administrators can manage users. No account changes are available to your role.</p></Panel>;
}
