// Backend API client. The browser calls /api/* on this origin; the Next server
// forwards it to the backend. The access token lives in sessionStorage (gone when
// the tab closes) and is sent only as an Authorization header.

export type Role = "viewer" | "trader" | "admin";

export interface Session {
  token: string;
  role: Role;
  username: string;
  expiresAt: string;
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
  const session: Session = {
    token: body.access_token,
    role: body.role,
    username,
    expiresAt: body.expires_at,
  };
  window.sessionStorage.setItem(KEY, JSON.stringify(session));
  return session;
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
  if (!res.ok) throw new ApiError(res.status, detail(body, `request failed (${res.status})`));
  return body as T;
}

export function post<T>(path: string, body?: unknown): Promise<T> {
  return api<T>(path, { method: "POST", body: body === undefined ? undefined : JSON.stringify(body) });
}
