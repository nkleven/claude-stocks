import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import ReportsPage from "./page";
import { downloadText } from "@/lib/export";

const state = vi.hoisted(() => ({ error: undefined as string | undefined }));
vi.mock("@/lib/export", () => ({ downloadText: vi.fn() }));
vi.mock("@/lib/useApi", () => ({ useApi: (path: string) => {
  const data = path.includes("/operator/") ? { runs: [], paper_run: { id: 8 } } :
    path.includes("limit=100") ? [{ session_date: "2024-07-10", updated_at: "2024-07-10T22:00:00Z", orders: 1 }] :
    { operator_digest: { lines: ["Opened AAA through sealed risk decision #4.", "SPY not available."] } };
  return { data, loading: false, error: path.includes("/2024-") ? state.error : undefined };
} }));
afterEach(() => { cleanup(); vi.clearAllMocks(); state.error = undefined; });

it("offers the same readable digest as a plain-text download, with its run label", () => {
  render(<ReportsPage />);
  expect(screen.getByText("Opened AAA through sealed risk decision #4.")).toBeDefined();
  fireEvent.click(screen.getByRole("button", { name: "Download digest" }));
  expect(downloadText).toHaveBeenCalledWith(
    "Paper trading digest - trading-run-8-daily-2024-07-10\n\nOpened AAA through sealed risk decision #4.\n\nSPY not available.\n\nPaper results do not predict future returns or promise profit.",
    "trading-run-8-daily-2024-07-10.txt", "text/plain",
  );
});
it("does not export retained stale report data after a failed refresh", () => {
  state.error = "The selected report could not be refreshed.";
  render(<ReportsPage />);
  expect((screen.getByRole("button", { name: "Download digest" }) as HTMLButtonElement).disabled).toBe(true);
  expect((screen.getByRole("button", { name: "Download exact JSON" }) as HTMLButtonElement).disabled).toBe(true);
});
