import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { api, post } from "@/lib/api";
import type { AutopilotStatus, OperatorOverview } from "@/lib/overview";
import Overview from "./page";

vi.mock("@/lib/api", () => ({
  api: vi.fn(), post: vi.fn(), canTrade: (role: string) => role === "trader",
}));
vi.mock("@/components/Shell", () => ({ useSession: () => ({ role: "trader" }) }));

let state: AutopilotStatus;
let data: OperatorOverview;
beforeEach(() => {
  const next = new Date(Date.now() + 3_600_000).toISOString();
  state = {
    mode: "paper", state: "running", desired_state: "running", reason: "Risk checks remain mandatory.",
    entries_allowed: true, exits_allowed: true,
    market_clock: { is_open: false, timestamp: new Date().toISOString(), next_open: next, next_close: null },
    next_job: { kind: "trading_cycle", scheduled_at: next },
  };
  data = {
    mode: "paper", generated_at: new Date().toISOString(), paper_run: null, account: null,
    equity: [], activity: [], benchmark_synthetic: false,
    timeline: [{ kind: "trading_cycle", scheduled_at: next, status: "upcoming", attempts: 0, failed_attempts: 0, error: null }],
    validation: { days: 0, target_days: 90, closed_trades: 0, target_trades: 150, counts_for_validation: false },
  };
  vi.mocked(api).mockReset().mockImplementation((path) => Promise.resolve(path.endsWith("/overview") ? data : state));
  vi.mocked(post).mockReset();
});
afterEach(cleanup);

describe("paper control center", () => {
  it("explains the next cycle instead of presenting a meaningless empty state", async () => {
    render(<Overview />);
    expect(await screen.findByText(/The next trading cycle is scheduled/)).toBeDefined();
    expect(screen.getByText("Market closed")).toBeDefined();
    expect(screen.getByText(/Pause stops new entries/)).toBeDefined();
    expect(screen.getByRole("button", { name: "Pause entries" })).toHaveProperty("disabled", true);
  });

  it("requires a reason and records an actual pause request without touching the kill switch", async () => {
    vi.mocked(post).mockImplementation(async () => {
      state = { ...state, state: "paused", desired_state: "paused", reason: "Taking a break." };
      return state;
    });
    render(<Overview />);
    const reason = await screen.findByLabelText("Reason for pausing");
    fireEvent.change(reason, { target: { value: "Taking a break." } });
    fireEvent.click(screen.getByRole("button", { name: "Pause entries" }));
    await waitFor(() => expect(post).toHaveBeenCalledWith("/api/v1/autopilot/pause", { reason: "Taking a break." }));
    expect(await screen.findByText("Request recorded: Taking a break.")).toBeDefined();
    expect(await screen.findByRole("button", { name: "Resume entries" })).toBeDefined();
  });

  it("never offers a paper automation mutation in live mode", async () => {
    state = { ...state, mode: "live" };
    render(<Overview />);
    expect(await screen.findByText(/Read-only: these controls never operate in live mode/)).toBeDefined();
    expect(screen.queryByRole("button", { name: "Pause entries" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Resume entries" })).toBeNull();
    expect(post).not.toHaveBeenCalled();
  });

  it("shows a first-session checklist from recorded jobs until a cycle completes", async () => {
    const at = new Date().toISOString();
    state = {
      ...state,
      last_runs: {
        reconciliation: { status: "ok", started_at: at, finished_at: at, error: null },
        ingestion: { status: "failed", started_at: at, finished_at: at, error: "provider unavailable" },
        market_analysis: null, trading_cycle: null,
      },
    };
    render(<Overview />);
    expect(await screen.findByRole("heading", { name: "Getting ready for the first paper session" })).toBeDefined();
    expect(screen.getByText(/retried every 5 minutes.*provider unavailable/)).toBeDefined();
    expect(screen.getByText(/Without a scan, the next session uses the configured stock list/)).toBeDefined();
    expect(screen.getByText(/this checklist is not a promise of a trade/)).toBeDefined();
  });

  it("hides the checklist after the first completed cycle and without job records", async () => {
    const at = new Date().toISOString();
    state = { ...state, last_runs: { trading_cycle: { status: "succeeded", started_at: at, finished_at: at, error: null } } };
    const { unmount } = render(<Overview />);
    await screen.findByText(/The next trading cycle is scheduled/);
    expect(screen.queryByRole("heading", { name: "Getting ready for the first paper session" })).toBeNull();
    unmount();
    state = { ...state, last_runs: undefined };
    render(<Overview />);
    await screen.findByText(/The next trading cycle is scheduled/);
    expect(screen.queryByRole("heading", { name: "Getting ready for the first paper session" })).toBeNull();
  });
});
