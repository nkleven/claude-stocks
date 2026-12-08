// Backend API client. The browser calls /api/* on this origin; the Next server
// forwards it to the backend. The access token lives in sessionStorage (gone when
// the tab closes) and is sent only as an Authorization header.

export type Role = "viewer" | "trader" | "admin";

export interface Session {
  token: string;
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
  ) {
    super(message);
  }
}

const KEY = "ats.session";
/** The API's 403 detail while the account must change its password. */
export const PASSWORD_CHANGE_REQUIRED = "password_change_required";

interface TokenBody {
  access_token: string;
  role: Role;
  expires_at: string;
  password_change_required?: boolean;
}

function store(username: string, body: TokenBody): Session {
  const session: Session = {
    token: body.access_token,
    role: body.role,
    username,
    expiresAt: body.expires_at,
    mustChangePassword: Boolean(body.password_change_required),
  };
  window.sessionStorage.setItem(KEY, JSON.stringify(session));
  return session;
}

export function getSession(): Session | null {
  if (typeof window === "undefined") return null;
  try {
    const raw = window.sessionStorage.getItem(KEY);
    if (!raw) return null;
    const s = JSON.parse(raw) as Session;
    if (!s.token || new Date(s.expiresAt).getTime() <= Date.now()) {
      window.sessionStorage.removeItem(KEY);
      return null;
    }
    return s;
  } catch {
    return null;
  }
}

export function clearSession(): void {
  if (typeof window !== "undefined") window.sessionStorage.removeItem(KEY);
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

export async function login(username: string, password: string): Promise<Session> {
  const res = await fetch("/api/v1/auth/token", {
    method: "POST",
    headers: { "Content-Type": "application/x-www-form-urlencoded" },
    body: new URLSearchParams({ username, password }),
  });
  const body = await res.json().catch(() => null);
  if (!res.ok) throw new ApiError(res.status, detail(body, "login failed"));
  return store(username, body as TokenBody);
}

/** Change the signed-in user's password; the API revokes the old token and
 *  returns a new one, which replaces the stored session. */
export async function changePassword(currentPassword: string, newPassword: string): Promise<Session> {
  const session = getSession();
  if (!session) throw new ApiError(401, "not signed in");
  const body = await post<TokenBody>("/api/v1/auth/password", {
    current_password: currentPassword,
    new_password: newPassword,
  });
  return store(session.username, body);
}

export async function api<T>(path: string, init: RequestInit = {}): Promise<T> {
  const session = getSession();
  if (!session) throw new ApiError(401, "not signed in");
  const headers = new Headers(init.headers);
  headers.set("Authorization", `Bearer ${session.token}`);
  if (init.body && !headers.has("Content-Type")) headers.set("Content-Type", "application/json");
  const res = await fetch(path, { ...init, headers, cache: "no-store" });
  const body = res.status === 204 ? null : await res.json().catch(() => null);
  if (res.status === 401) {
    clearSession();
    window.dispatchEvent(new Event("ats:signed-out"));
  }
  const message = detail(body, `request failed (${res.status})`);
  if (res.status === 403 && message === PASSWORD_CHANGE_REQUIRED) {
    window.dispatchEvent(new Event("ats:password-change-required"));
  }
  if (!res.ok) throw new ApiError(res.status, message);
  return body as T;
}

export function post<T>(path: string, body?: unknown): Promise<T> {
  return api<T>(path, { method: "POST", body: body === undefined ? undefined : JSON.stringify(body) });
}
