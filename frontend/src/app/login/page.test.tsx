import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { login, type Role } from "@/lib/api";
import LoginPage from "./page";

const { router } = vi.hoisted(() => ({ router: { replace: vi.fn() } }));
vi.mock("next/navigation", () => ({ useRouter: () => router }));
vi.mock("@/lib/api", async (original) => ({
  ...await original<typeof import("@/lib/api")>(), login: vi.fn(),
}));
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
