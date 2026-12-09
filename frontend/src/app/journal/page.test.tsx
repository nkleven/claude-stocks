import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import type { Journal } from "@/lib/operator";
import JournalPage from "./page";

const state = vi.hoisted(() => ({ loading: false, paths: [] as string[] }));
const run = { id: 4, broker: "simulated", label: "Separate practice run", started_at: "2024-07-10T15:00:00Z", ended_at: null, simulated: true };
const journal: Journal = {
  mode: "paper", paper_run: run, runs: [run, { ...run, id: 3, label: "Archived experiment", ended_at: run.started_at }],
  trades: [{ id: 42, symbol: "AAA", strategy: "trend_following", direction: "long", status: "open", qty: 12, entry_price: 100, entry_at: run.started_at, stop_price: 97, target_price: 106, exit_price: null, exit_at: null, exit_reason: null, realized_pnl: null }],
  has_more: false, offset: 0, note: "One run at a time.",
};
vi.mock("@/lib/useApi", () => ({ useApi: (path: string) => {
  state.paths.push(path); return { data: journal, loading: state.loading, error: undefined, reload: vi.fn() };
} }));
vi.mock("./DecisionChain", () => ({ DecisionChain: ({ id, run }: { id: number; run: number }) => <p>Evidence for trade {id} in run {run}</p> }));
beforeEach(() => { state.paths = []; state.loading = false; window.history.replaceState({}, "", "/journal"); });
afterEach(cleanup);

it("opens a linked decision chain even if the trade is outside the displayed page", async () => {
  window.history.replaceState({}, "", "/journal?trade=77");
  render(<JournalPage />);
  expect(await screen.findByText("Evidence for trade 77 in run 4")).toBeDefined();
  expect(screen.queryByText("Evidence for trade 42 in run 4")).toBeNull();
  fireEvent.click(screen.getByText("Explain trade #42"));
  expect(await screen.findByText("Evidence for trade 42 in run 4")).toBeDefined();
});
it("sends explicit archived-run filters and prevents stale CSV export during a reload", async () => {
  const { rerender } = render(<JournalPage />);
  fireEvent.change(screen.getByLabelText("Paper run"), { target: { value: "3" } });
  fireEvent.change(screen.getByLabelText("Symbol"), { target: { value: "AAA" } });
  fireEvent.change(screen.getByLabelText("Status"), { target: { value: "closed" } });
  fireEvent.click(screen.getByRole("button", { name: "Apply filters" }));
  await waitFor(() => expect(state.paths.at(-1)).toContain("symbol=AAA&status=closed&paper_run_id=3"));
  state.loading = true; rerender(<JournalPage />);
  expect(screen.getByRole("button", { name: "Export this page as CSV" })).toHaveProperty("disabled", true);
});
