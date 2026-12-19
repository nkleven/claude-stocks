import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { login, type Role } from "@/lib/api";
import { passkeyProblem, signInWithPasskey } from "@/lib/passkeys";
import LoginPage from "./page";

const { router } = vi.hoisted(() => ({ router: { replace: vi.fn() } }));
vi.mock("next/navigation", () => ({ useRouter: () => router }));
vi.mock("@/lib/api", async (original) => ({
  ...await original<typeof import("@/lib/api")>(), login: vi.fn(),
}));
vi.mock("@/lib/passkeys", () => ({ passkeyProblem: vi.fn(() => undefined), signInWithPasskey: vi.fn() }));
beforeEach(() => vi.clearAllMocks());
afterEach(cleanup);

it.each<{ role: Role; pending: boolean; destination: string }>([
  { role: "admin", pending: true, destination: "/setup" },
  { role: "trader", pending: true, destination: "/change-password" },
  { role: "admin", pending: false, destination: "/" },
])("routes $role with password change $pending to $destination", async ({ role, pending, destination }) => {
  vi.mocked(login).mockResolvedValue({
    role, mustChangePassword: pending, username: "operator", expiresAt: "2099-01-01T00:00:00Z",
  });
  render(<LoginPage />);
  fireEvent.change(screen.getByLabelText("Username"), { target: { value: "operator" } });
  fireEvent.change(screen.getByLabelText("Password"), { target: { value: "test-password" } });
  fireEvent.click(screen.getByRole("button", { name: "Sign in" }));
  await waitFor(() => expect(router.replace).toHaveBeenCalledWith(destination));
});

it("signs in with a passkey without a username or password", async () => {
  vi.mocked(signInWithPasskey).mockResolvedValue({
    role: "admin", mustChangePassword: false, username: "operator", expiresAt: "2099-01-01T00:00:00Z",
  });
  render(<LoginPage />);
  fireEvent.click(await screen.findByRole("button", { name: "Sign in with a passkey" }));
  await waitFor(() => expect(router.replace).toHaveBeenCalledWith("/"));
  expect(login).not.toHaveBeenCalled();
});

it("explains why passkeys are unavailable instead of offering a button that cannot work", async () => {
  vi.mocked(passkeyProblem).mockReturnValue("Passkeys need a host name, not an IP address. Open http://localhost:3000 instead.");
  render(<LoginPage />);
  expect(await screen.findByText(/Open http:\/\/localhost:3000 instead/)).toBeDefined();
  expect(screen.queryByRole("button", { name: "Sign in with a passkey" })).toBeNull();
});
