// Backend API client. The browser calls /api/* on this origin; the Next server
// forwards it to the backend. Credentials are host-only httpOnly cookies;
// JavaScript keeps only non-sensitive session metadata in memory.

export type Role = "viewer" | "trader" | "admin";

export interface Session {
  role: Role;
  username: string;
  expiresAt: string;
  /** Signed in with a one-time/default password: only /change-password works. */
  mustChangePassword?: boolean;
}

export class ApiError extends Error {
  constructor(
    public status: number,
    message: string,
    public body?: unknown,
  ) {
    super(message);
  }
}

let currentSession: Session | null = null;
/** The API's 403 detail while the account must change its password. */
export const PASSWORD_CHANGE_REQUIRED = "password_change_required";

export interface SessionBody {
  username: string;
  role: Role;
  expires_at: string;
  password_change_required?: boolean;
}

function store(body: SessionBody): Session {
  const session: Session = {
    role: body.role,
    username: body.username,
    expiresAt: body.expires_at,
    mustChangePassword: Boolean(body.password_change_required),
  };
  currentSession = session;
  return session;
}

/** Keep the metadata of a session the API just opened (password or passkey sign-in). */
export function acceptSession(body: SessionBody): Session {
  return store(body);
}

export function getSession(): Session | null {
  if (typeof window === "undefined") return null;
  if (currentSession && new Date(currentSession.expiresAt).getTime() <= Date.now()) clearSession();
  return currentSession;
}

export function clearSession(): void {
  currentSession = null;
}

export async function restoreSession(): Promise<Session> {
  return store(await api<SessionBody>("/api/v1/auth/session"));
}

/** Sign out of this browser only. */
export async function logout(): Promise<void> {
  await post("/api/v1/auth/logout");
  clearSession();
}

/** Revoke every session and bearer token this user holds, on every device. */
export async function logoutEverywhere(): Promise<void> {
  await post("/api/v1/auth/logout-all");
  clearSession();
}

export function canTrade(role: Role | undefined): boolean {
  return role === "trader" || role === "admin";
}

export function isAdmin(role: Role | undefined): boolean {
  return role === "admin";
}

function detail(body: unknown, fallback: string): string {
  if (body && typeof body === "object" && "detail" in body) {
    const d = (body as { detail: unknown }).detail;
    if (typeof d === "string") return d;
    if (d && typeof d === "object" && "message" in d && typeof d.message === "string") return d.message;
    if (Array.isArray(d)) return d.map((x) => (x as { msg?: string }).msg ?? "invalid").join("; ");
  }
  return fallback;
}

export async function login(username: string, password: string, code = ""): Promise<Session> {
  const form = new URLSearchParams({ username, password });
  if (code.trim()) form.set(/^[0-9 ]{6,8}$/.test(code.trim()) ? "otp" : "recovery_code", code.trim());
  const res = await fetch("/api/v1/auth/session", {
    method: "POST",
    credentials: "same-origin",
    headers: { "Content-Type": "application/x-www-form-urlencoded" },
    body: form,
  });
  const body = await res.json().catch(() => null);
  if (!res.ok) {
    const message = detail(body, "Sign-in failed. Check your connection and try again.");
    throw new ApiError(res.status, message === "mfa_required" ? "This account uses two-factor sign-in. Enter your authenticator code or a saved recovery code, or sign in with your passkey." : message);
  }
  return store(body as SessionBody);
}

/** Rotate the password and secure cookie; other sessions are revoked. */
export async function changePassword(currentPassword: string, newPassword: string): Promise<Session> {
  const session = getSession();
  if (!session) throw new ApiError(401, "not signed in");
  const body = await post<SessionBody>("/api/v1/auth/password", {
    current_password: currentPassword,
    new_password: newPassword,
  });
  return store(body);
}

export async function api<T>(path: string, init: RequestInit = {}): Promise<T> {
  const headers = new Headers(init.headers);
  headers.delete("Authorization");
  if (!["GET", "HEAD", "OPTIONS"].includes((init.method ?? "GET").toUpperCase())) {
    const csrf = document.cookie.split("; ").find((value) => value.startsWith("__Host-ats_csrf="))?.split("=")[1];
    if (!csrf) throw new ApiError(403, "Session safety check is missing. Reload the page and sign in again.");
    headers.set("X-CSRF-Token", csrf);
  }
  if (init.body && !headers.has("Content-Type")) headers.set("Content-Type", "application/json");
  const res = await fetch(path, { ...init, headers, credentials: "same-origin", cache: "no-store" });
  const body = res.status === 204 ? null : await res.json().catch(() => null);
  if (res.status === 401) {
    clearSession();
    window.dispatchEvent(new Event("ats:signed-out"));
  }
  const message = detail(body, `request failed (${res.status})`);
  if (res.status === 403 && message === PASSWORD_CHANGE_REQUIRED) {
    window.dispatchEvent(new Event("ats:password-change-required"));
  }
  if (!res.ok) throw new ApiError(res.status, message, body);
  return body as T;
}

export function post<T>(path: string, body?: unknown): Promise<T> {
  return api<T>(path, { method: "POST", body: body === undefined ? undefined : JSON.stringify(body) });
}
