import { afterEach, describe, expect, it, vi } from "vitest";
import { api, ApiError, canTrade, getSession, isAdmin, login } from "./api";

const future = new Date(Date.now() + 3600_000).toISOString();

function reply(status: number, body: unknown) {
  return vi.fn().mockResolvedValue(new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } }));
}

afterEach(() => {
  vi.unstubAllGlobals();
  sessionStorage.clear();
});

describe("api client", () => {
  it("logs in, stores the session and sends the bearer token", async () => {
    vi.stubGlobal("fetch", reply(200, { access_token: "tok", token_type: "bearer", expires_at: future, role: "trader" }));
    const s = await login("ops", "pw");
    expect(s.role).toBe("trader");
    expect(getSession()?.token).toBe("tok");
    const f = reply(200, { ok: true });
    vi.stubGlobal("fetch", f);
    await api("/api/v1/risk/status");
    expect((f.mock.calls[0][1].headers as Headers).get("Authorization")).toBe("Bearer tok");
  });

  it("drops the session on 401 and surfaces the server's message", async () => {
    sessionStorage.setItem("ats.session", JSON.stringify({ token: "t", role: "viewer", username: "v", expiresAt: future }));
    const signedOut = vi.fn();
    window.addEventListener("ats:signed-out", signedOut);
    vi.stubGlobal("fetch", reply(401, { detail: "token expired" }));
    await expect(api("/x")).rejects.toEqual(new ApiError(401, "token expired"));
    expect(getSession()).toBeNull();
    expect(signedOut).toHaveBeenCalled();
  });

  it("forgets expired sessions and gates roles", () => {
    sessionStorage.setItem("ats.session", JSON.stringify({ token: "t", role: "admin", username: "a", expiresAt: "2000-01-01T00:00:00Z" }));
    expect(getSession()).toBeNull();
    expect(canTrade("viewer")).toBe(false);
    expect(canTrade("trader")).toBe(true);
    expect(isAdmin("trader")).toBe(false);
  });
});
