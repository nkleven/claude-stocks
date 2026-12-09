import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { WebhookSettings } from "./WebhookSettings";
import { post } from "@/lib/api";

vi.mock("@/lib/api", () => ({ post: vi.fn() }));
vi.mock("@/lib/useApi", () => ({ useApi: () => ({
  data: { version: 3, configured: true, format: "generic" }, loading: false, reload: vi.fn(),
}) }));
afterEach(() => { cleanup(); vi.clearAllMocks(); });

it("sends a versioned secret replacement and clears secret inputs only after saving", async () => {
  vi.mocked(post).mockResolvedValue({ version: 4, configured: true });
  render(<WebhookSettings reason="Connect the operator channel." />);
  const url = screen.getByLabelText("Webhook URL (secret)") as HTMLInputElement;
  fireEvent.change(url, { target: { value: "https://hooks.example.invalid/private-test" } });
  fireEvent.click(screen.getByRole("button", { name: "Save encrypted webhook" }));
  await waitFor(() => expect(post).toHaveBeenCalledWith("/api/v1/notifications/webhook", {
    expected_version: 3, reason: "Connect the operator channel.", format: "generic",
    url: "https://hooks.example.invalid/private-test", authorization: "", token: "", user: "",
  }));
  await waitFor(() => expect(url.value).toBe(""));
});

it("does not mistake successful email for a successful webhook test", async () => {
  vi.mocked(post).mockResolvedValue({ status: "sent", channels: ["email"], reason: "webhook: refused" });
  render(<WebhookSettings reason="Review the operator channel." />);
  fireEvent.click(screen.getByRole("button", { name: "Send test webhook" }));
  expect((await screen.findByRole("alert")).textContent).toContain("Webhook test was not accepted");
  expect(screen.queryByText("Webhook accepted the test.")).toBeNull();
});
