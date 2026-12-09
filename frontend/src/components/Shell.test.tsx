import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError, logout, restoreSession } from "@/lib/api";
import { Shell } from "./Shell";

const { router } = vi.hoisted(() => ({ router: { replace: vi.fn() } }));
vi.mock("next/navigation", () => ({
  usePathname: () => "/",
  useRouter: () => router,
}));
vi.mock("@/lib/api", async (original) => ({
  ...await original<typeof import("@/lib/api")>(),
  restoreSession: vi.fn(),
  logout: vi.fn(),
}));
vi.mock("@/lib/useApi", () => ({ useApi: () => ({ data: undefined }) }));

beforeEach(() => {
  vi.clearAllMocks();
  vi.mocked(restoreSession).mockResolvedValue({
    username: "operator", role: "trader", expiresAt: "2099-01-01T00:00:00Z",
  });
  vi.mocked(logout).mockResolvedValue(undefined);
});
afterEach(cleanup);

function dashboard() {
  render(<Shell><p>Private dashboard data</p></Shell>);
}

describe("Server-verified browser sessions", () => {
  it("restores a session after reload and signs out through the server", async () => {
    dashboard();
    await screen.findByText("Private dashboard data");
    expect(restoreSession).toHaveBeenCalledOnce();
    fireEvent.click(screen.getByRole("button", { name: "Sign out" }));
    await waitFor(() => expect(router.replace).toHaveBeenCalledWith("/login"));
    expect(logout).toHaveBeenCalledOnce();
    expect(screen.queryByText("Private dashboard data")).toBeNull();
  });

  it("does not mistake a server outage for an expired session or expose children", async () => {
    vi.mocked(restoreSession).mockRejectedValue(new ApiError(503, "Connection unavailable"));
    dashboard();
    expect((await screen.findByRole("alert")).textContent).toContain("Connection unavailable");
    expect(screen.queryByText("Private dashboard data")).toBeNull();
    expect(router.replace).not.toHaveBeenCalled();
  });

  it("redirects an expired server session to sign-in", async () => {
    vi.mocked(restoreSession).mockRejectedValue(new ApiError(401, "Session expired"));
    dashboard();
    await waitFor(() => expect(router.replace).toHaveBeenCalledWith("/login"));
    expect(screen.queryByText("Private dashboard data")).toBeNull();
  });

  it("shows failed server sign-out without claiming the session was revoked", async () => {
    vi.mocked(logout).mockRejectedValue(new ApiError(503, "Could not reach sign-out server"));
    dashboard();
    await screen.findByText("Private dashboard data");
    fireEvent.click(screen.getByRole("button", { name: "Sign out" }));
    expect((await screen.findByRole("alert")).textContent).toContain("Could not reach sign-out server");
    expect(screen.queryByText("Private dashboard data")).not.toBeNull();
    expect(router.replace).not.toHaveBeenCalled();
    expect(screen.getByRole("button", { name: "Sign out" })).toHaveProperty("disabled", false);
  });
});
