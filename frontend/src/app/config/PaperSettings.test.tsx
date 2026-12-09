import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Role } from "@/lib/api";
import { post } from "@/lib/api";
import { PaperResetPanel, SettingsEditor, type SettingsState } from "./PaperSettings";

let role: Role = "admin";
vi.mock("@/components/Shell", () => ({ useSession: () => ({ role }) }));
vi.mock("@/lib/api", async (original) => ({
  ...await original<typeof import("@/lib/api")>(), post: vi.fn(),
}));
vi.mock("@/lib/useApi", () => ({
  useApi: (path: string) => ({
    data: path.endsWith("/versions")
      ? [{ version: 1, actor: "admin", reason: "Earlier reviewed settings", created_at: "2026-01-02T10:00:00Z" }]
      : path.endsWith("/strategies")
        ? { strategies: [{ strategy: "trend_following", benched: true, reason: "Negative paper results" }] }
        : path.endsWith("/paper-runs")
          ? { reset_available: true, active: { id: 7, label: "Current paper run", broker: "simulated" }, pending: null, runs: [] }
          : { state: "running" },
    loading: false, error: undefined, reload: () => {},
  }),
}));

const risk = {
  max_risk_per_trade_pct: 0.005, max_open_positions: 5, max_position_pct: 0.2,
  max_gross_exposure_pct: 0.8, max_daily_loss_pct: 0.015, max_drawdown_pct: 0.08,
  max_portfolio_risk_pct: 0.02, max_sector_exposure_pct: 0.4,
  max_correlated_exposure_pct: 0.25, max_orders_per_day: 20,
  max_participation_of_adv: 0.01, min_avg_dollar_volume: 20_000_000,
};
const config = {
  ai: { weekly_maintenance_enabled: false, auto_promote_in_paper: false, paper_promotion_margin: 0.02 },
  risk,
  schedule: { trading_window_start: "09:45", trading_window_end: "15:45" },
  autopilot: {
    universe_mode: "both", max_scanner_symbols: 20, auto_clear_daily_loss_halt: true,
    auto_disable_strategy: false, strategy_min_closed_trades: 20, strategy_max_drawdown_pct: 0.08,
  },
  strategies: { trend_following: { enabled: true } },
  notifications: { enabled: true, min_severity: "info", disabled_kinds: [], dedup_minutes: 60, max_per_hour: 30 },
};
const state: SettingsState = {
  version: 2, writable: true, base_changed: false, config_sha256: "test-settings",
  config, defaults: config, risk_ceilings: { ...risk, max_open_positions: 8 },
  notification_kinds: ["autopilot"],
};
const difference = { changes: [{ path: "risk.max_open_positions", before: 5, after: 3 }] };

beforeEach(() => {
  role = "admin";
  vi.mocked(post).mockReset();
  vi.mocked(post).mockResolvedValue(difference);
  Object.defineProperty(HTMLDialogElement.prototype, "showModal", {
    configurable: true, value() { this.open = true; },
  });
  Object.defineProperty(HTMLDialogElement.prototype, "close", {
    configurable: true, value() { this.open = false; },
  });
});
afterEach(cleanup);

function editor(settings: SettingsState = state) {
  const saved = vi.fn();
  render(<SettingsEditor state={settings} profiles={[]} saved={saved} reload={() => {}} />);
  fireEvent.change(screen.getByLabelText("Why are you making this change?"), { target: { value: "Choose tighter paper risk" } });
  return saved;
}

describe("Reviewed paper settings", () => {
  it("makes paper research and automatic promotion explicit reviewed opt-ins", async () => {
    editor();
    const automatic = screen.getByLabelText("Opt in to automatic paper promotion");
    expect(automatic.hasAttribute("disabled")).toBe(true);
    fireEvent.click(screen.getByLabelText("Enable weekly paper model research"));
    fireEvent.click(automatic);
    fireEvent.click(screen.getByRole("button", { name: "Review changes" }));
    fireEvent.click(await screen.findByRole("button", { name: "Confirm and save" }));
    await waitFor(() => expect(post).toHaveBeenLastCalledWith(
      "/api/v1/settings", expect.objectContaining({
        patch: expect.objectContaining({ ai: {
          weekly_maintenance_enabled: true, auto_promote_in_paper: true, paper_promotion_margin: 0.02,
        } }),
      }),
    ));
  });
  it("previews first, then saves the human reason and expected version", async () => {
    const saved = editor();
    fireEvent.change(screen.getByLabelText(/^Open positions/), { target: { value: "3" } });
    expect(post).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Review changes" }));
    fireEvent.click(await screen.findByRole("button", { name: "Confirm and save" }));
    await waitFor(() => expect(saved).toHaveBeenCalledOnce());
    expect(post).toHaveBeenNthCalledWith(1, "/api/v1/settings/preview", expect.objectContaining({ expected_version: 2 }));
    expect(post).toHaveBeenNthCalledWith(2, "/api/v1/settings", expect.objectContaining({
      expected_version: 2, reason: "Choose tighter paper risk",
      patch: expect.objectContaining({ risk: expect.objectContaining({ max_open_positions: 3 }) }),
    }));
  });
  it("invalidates the review when a draft field changes", async () => {
    editor();
    fireEvent.click(screen.getByRole("button", { name: "Review changes" }));
    await screen.findByRole("button", { name: "Confirm and save" });
    fireEvent.change(screen.getByLabelText(/^Open positions/), { target: { value: "2" } });
    expect(screen.queryByRole("button", { name: "Confirm and save" })).toBeNull();
    expect(post).toHaveBeenCalledTimes(1);
  });
  it("previews rollback without implicitly resuming a selected benched strategy", async () => {
    editor();
    fireEvent.click(screen.getByLabelText(/Explicitly resume trend following/));
    fireEvent.click(screen.getByRole("button", { name: "Review version 1" }));
    fireEvent.click(await screen.findByRole("button", { name: "Confirm and save" }));
    await waitFor(() => expect(post).toHaveBeenCalledTimes(2));
    expect(post).toHaveBeenLastCalledWith("/api/v1/settings/rollback/1", {
      expected_version: 2, reason: "Choose tighter paper risk",
    });
  });
  it.each(["viewer", "live"])("leaves all mutations disabled for %s", (scenario) => {
    role = scenario === "viewer" ? "viewer" : "admin";
    editor({ ...state, writable: scenario !== "live" });
    const button = screen.getByRole("button", { name: "Review changes" });
    expect(button.closest("fieldset")).toHaveProperty("disabled", true);
    fireEvent.click(button);
    expect(post).not.toHaveBeenCalled();
  });
});

describe("Typed paper reset", () => {
  async function submitReset() {
    render(<PaperResetPanel />);
    fireEvent.click(screen.getByRole("button", { name: "Reset paper account" }));
    fireEvent.change(screen.getByLabelText("New paper run label"), { target: { value: "Second experiment" } });
    fireEvent.change(screen.getByLabelText("Reason"), { target: { value: "Measure a new paper run" } });
    const confirm = screen.getByRole("button", { name: "Confirm paper reset" });
    fireEvent.change(screen.getByLabelText("Type RESET PAPER ACCOUNT"), { target: { value: "yes" } });
    expect(confirm).toHaveProperty("disabled", true);
    expect(post).not.toHaveBeenCalled();
    fireEvent.change(screen.getByLabelText("Type RESET PAPER ACCOUNT"), { target: { value: "RESET PAPER ACCOUNT" } });
    fireEvent.click(confirm);
    await waitFor(() => expect(post).toHaveBeenCalledOnce());
  }
  it("requires the exact phrase and sends the current run plus an idempotency ID", async () => {
    vi.mocked(post).mockResolvedValue({ status: "completed" });
    await submitReset();
    await screen.findByText(/Paper reset completed/);
    expect(post).toHaveBeenCalledWith("/api/v1/paper-runs/reset", expect.objectContaining({
      operation_id: expect.any(String), expected_run_id: 7, label: "Second experiment",
      confirmation: "RESET PAPER ACCOUNT", reason: "Measure a new paper run",
    }));
  });
  it("does not claim completion for a success-shaped unfinished response", async () => {
    vi.mocked(post).mockResolvedValue({ status: "failed" });
    await submitReset();
    await screen.findAllByText(/not confirmed complete/);
    expect(screen.queryByText(/Paper reset completed/)).toBeNull();
    expect(screen.getByRole("dialog")).toHaveProperty("open", true);
  });
});
