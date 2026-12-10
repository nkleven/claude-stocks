import { afterEach, describe, expect, it, vi } from "vitest";
import { api, canTrade, changePassword, clearSession, getSession, isAdmin, login, post, restoreSession } from "./api";

const future = new Date(Date.now() + 3600_000).toISOString();

function reply(status: number, body: unknown) {
  return vi.fn().mockResolvedValue(new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } }));
}

afterEach(() => {
  vi.unstubAllGlobals();
  sessionStorage.clear();
  clearSession();
  document.cookie = "__Host-ats_csrf=; Max-Age=0; Path=/; Secure";
});

describe("api client", () => {
  it("logs in with cookies, retaining no credential in browser storage or headers", async () => {
    const persistentWrite = vi.fn();
    vi.stubGlobal("localStorage", { setItem: persistentWrite });
    const signIn = reply(200, { username: "ops", expires_at: future, role: "trader" });
    vi.stubGlobal("fetch", signIn);
    const s = await login("ops", "pw");
    expect(s.role).toBe("trader");
    expect(getSession()?.username).toBe("ops");
    expect(sessionStorage.length).toBe(0);
    expect(persistentWrite).not.toHaveBeenCalled();
    expect(signIn.mock.calls[0][0]).toBe("/api/v1/auth/session");
    const f = reply(200, { ok: true });
    vi.stubGlobal("fetch", f);
    await api("/api/v1/risk/status");
    expect((f.mock.calls[0][1].headers as Headers).has("Authorization")).toBe(false);
    expect(f.mock.calls[0][1].credentials).toBe("same-origin");
  });

  it("drops the session on 401 and surfaces the server's message", async () => {
    vi.stubGlobal("fetch", reply(200, { username: "v", role: "viewer", expires_at: future }));
    await restoreSession();
    const signedOut = vi.fn();
    window.addEventListener("ats:signed-out", signedOut);
    vi.stubGlobal("fetch", reply(401, { detail: "token expired" }));
    await expect(api("/x")).rejects.toMatchObject({ status: 401, message: "token expired" });
    expect(getSession()).toBeNull();
    expect(signedOut).toHaveBeenCalled();
  });

  it("forgets expired metadata and gates roles", async () => {
    vi.stubGlobal("fetch", reply(200, { username: "a", role: "admin", expires_at: "2000-01-01T00:00:00Z" }));
    await restoreSession();
    expect(getSession()).toBeNull();
    expect(canTrade("viewer")).toBe(false);
    expect(canTrade("trader")).toBe(true);
    expect(isAdmin("trader")).toBe(false);
  });

  it("flags a session that must change its password and replaces it after the change", async () => {
    vi.stubGlobal("fetch", reply(200, { username: "admin", expires_at: future, role: "admin", password_change_required: true }));
    expect((await login("admin", "default")).mustChangePassword).toBe(true);
    document.cookie = "__Host-ats_csrf=signed-value; Secure; Path=/";
    const f = reply(200, { username: "admin", expires_at: future, role: "admin", password_change_required: false });
    vi.stubGlobal("fetch", f);
    const s = await changePassword("default", "My-Own-Passw0rd!");
    expect(f.mock.calls[0][0]).toBe("/api/v1/auth/password");
    expect(JSON.parse(f.mock.calls[0][1].body)).toEqual({ current_password: "default", new_password: "My-Own-Passw0rd!" });
    expect(s.mustChangePassword).toBe(false);
    expect(getSession()).toMatchObject({ username: "admin", mustChangePassword: false });
    expect((f.mock.calls[0][1].headers as Headers).get("X-CSRF-Token")).toBe("signed-value");
  });

  it("signals when the API requires a password change", async () => {
    vi.stubGlobal("fetch", reply(200, { username: "a", role: "admin", expires_at: future }));
    await restoreSession();
    const required = vi.fn();
    window.addEventListener("ats:password-change-required", required);
    vi.stubGlobal("fetch", reply(403, { detail: "password_change_required" }));
    await expect(api("/api/v1/users")).rejects.toMatchObject({ status: 403, message: "password_change_required" });
    expect(required).toHaveBeenCalled();
    expect(getSession()).not.toBeNull();
  });

  it("refuses a mutation without the session safety cookie before sending anything", async () => {
    const f = vi.fn();
    vi.stubGlobal("fetch", f);
    await expect(post("/api/v1/autopilot/resume", { reason: "Reviewed state" })).rejects.toThrow("safety check is missing");
    expect(f).not.toHaveBeenCalled();
  });

  it("sends a saved recovery code only in the sign-in form body", async () => {
    const f = reply(200, { username: "ops", role: "trader", expires_at: future });
    vi.stubGlobal("fetch", f);
    await login("ops", "pw", "aaaa-bbbb-cccc-dddd-eeee-ffff");
    const form = f.mock.calls[0][1].body as URLSearchParams;
    expect(form.get("recovery_code")).toBe("aaaa-bbbb-cccc-dddd-eeee-ffff");
    expect(form.has("otp")).toBe(false);
    expect(f.mock.calls[0][0]).not.toContain("aaaa");
    expect(sessionStorage.length).toBe(0);
  });
});
