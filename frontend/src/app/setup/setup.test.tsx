import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { useState } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { api, ApiError, post, restoreSession } from "@/lib/api";
import type { SetupSection, SetupStatus } from "@/lib/setup";
import SetupPage from "./page";
import { MfaStep, ReviewStep, StrategyStep } from "./steps";

vi.mock("@/components/Shell", () => ({
  useSession: () => ({ username: "admin", role: "admin", expiresAt: "2099-01-01T00:00:00Z" }),
}));
vi.mock("@/lib/api", async (original) => ({
  ...await original<typeof import("@/lib/api")>(),
  api: vi.fn(), post: vi.fn(), restoreSession: vi.fn(),
}));

function status(patch: Partial<SetupStatus> = {}): SetupStatus {
  return {
    version: 7, progress: {}, completed_at: null, mode: "paper", writable: true,
    password_change_required: false, mfa_enabled: false, mfa_required: false,
    vault_ready: true, credential_versions: {}, broker: null, connection_saved: false,
    simulator_available: true, paper_run_id: 0, equity: null, active_runs: {},
    config_sha256: "a".repeat(64), data_routing: { bars: "alpaca" }, providers: [],
    notifications: { enabled: true, email_configured: false, channels: ["log"] },
    ...patch,
  };
}

function props(current = status()) {
  return {
    status: current,
    act: async (task: () => Promise<void>) => { await task(); },
    done: vi.fn(async (_section: SetupSection, _skipped?: boolean) => {}),
    next: vi.fn(async () => {}),
    reload: vi.fn(async () => current),
  };
}

beforeEach(() => {
  vi.clearAllMocks();
  vi.mocked(api).mockResolvedValue(status());
  vi.mocked(post).mockResolvedValue({});
  vi.mocked(restoreSession).mockResolvedValue({
    username: "admin", role: "admin", expiresAt: "2099-01-01T00:00:00Z",
  });
  Object.defineProperty(HTMLDialogElement.prototype, "showModal", {
    configurable: true, value() { this.open = true; },
  });
  Object.defineProperty(HTMLDialogElement.prototype, "close", {
    configurable: true, value() { this.open = false; },
  });
  vi.stubGlobal("localStorage", { setItem: vi.fn(), getItem: vi.fn() });
  vi.stubGlobal("sessionStorage", { setItem: vi.fn(), getItem: vi.fn() });
});
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

describe("Resumable first-run setup", () => {
  it("resumes at the first unfinished step and saves an expected-version acknowledgement", async () => {
    vi.mocked(api).mockResolvedValueOnce(status()).mockResolvedValue(status({
      version: 8, progress: { mfa: true },
    }));
    render(<SetupPage />);
    await screen.findByRole("heading", { name: "Account security" });
    fireEvent.click(screen.getByRole("button", { name: "Skip optional two-factor sign-in" }));
    await screen.findByRole("heading", { name: "Paper account" });
    expect(post).toHaveBeenCalledWith("/api/v1/setup/steps/mfa", expect.objectContaining({
      expected_version: 7, skipped: true,
    }));
    expect(localStorage.setItem).not.toHaveBeenCalled();
    expect(sessionStorage.setItem).not.toHaveBeenCalled();
  });

  it("shows a real conflict instead of advancing with unsaved progress", async () => {
    vi.mocked(post).mockRejectedValue(new ApiError(409, "Setup changed. Refresh before continuing."));
    render(<SetupPage />);
    fireEvent.click(await screen.findByRole("button", { name: "Skip optional two-factor sign-in" }));
    expect((await screen.findByRole("alert")).textContent).toContain("Setup changed");
    expect(screen.getByRole("heading", { name: "Account security" })).toBeDefined();
    expect(screen.queryByRole("heading", { name: "Paper account" })).toBeNull();
  });

  it("does not offer an MFA skip when the installation requires administrator MFA", async () => {
    vi.mocked(api).mockResolvedValue(status({ mfa_required: true }));
    render(<SetupPage />);
    await screen.findByRole("heading", { name: "Account security" });
    expect(screen.queryByRole("button", { name: "Skip optional two-factor sign-in" })).toBeNull();
    expect(screen.getByRole("button", { name: "Set up an authenticator" })).toBeDefined();
  });

  it("requires typed connection consent and shows verified equity before continuing", async () => {
    const before = status({ progress: { mfa: true } });
    vi.mocked(api).mockResolvedValueOnce(before).mockResolvedValue(status({
      progress: { mfa: true, broker: false }, broker: "alpaca", connection_saved: true,
      credential_versions: { "paper-broker": 1 }, paper_run_id: 4, equity: 35000,
    }));
    render(<SetupPage />);
    await screen.findByRole("heading", { name: "Paper account" });
    fireEvent.change(screen.getByLabelText("Alpaca paper key ID"), { target: { value: "test-paper-key" } });
    fireEvent.change(screen.getByLabelText("Alpaca paper secret key"), { target: { value: "test-paper-secret" } });
    fireEvent.click(screen.getByRole("button", { name: "Review paper connection" }));
    const dialog = screen.getByRole("dialog", { name: "Connect this paper account?" });
    const confirm = within(dialog).getByRole("button", { name: "Validate and connect paper account" });
    expect(confirm).toHaveProperty("disabled", true);
    expect(post).not.toHaveBeenCalled();
    fireEvent.change(within(dialog).getByLabelText("Type CONNECT PAPER ACCOUNT"), {
      target: { value: "CONNECT PAPER ACCOUNT" },
    });
    fireEvent.click(confirm);
    await screen.findByText("Paper account equity: $35,000.00");
    expect(screen.getByRole("heading", { name: "Paper account" })).toBeDefined();
    expect(post).toHaveBeenCalledWith("/api/v1/setup/connection", expect.objectContaining({
      key_id: "test-paper-key", secret_key: "test-paper-secret",
      expected_setup_version: 7, expected_credential_version: 0,
      confirmation: "CONNECT PAPER ACCOUNT",
    }));
    expect(localStorage.setItem).not.toHaveBeenCalled();
    expect(sessionStorage.setItem).not.toHaveBeenCalled();
  });

  it("does not call a skipped notification a delivered test", async () => {
    vi.mocked(api).mockResolvedValue(status({
      progress: { mfa: true, broker: false, providers: true },
      connection_saved: true,
      notifications: { enabled: false, email_configured: true, channels: ["log", "email"] },
    }));
    vi.mocked(post).mockResolvedValue({ status: "skipped", reason: "Notifications are disabled", channels: [] });
    render(<SetupPage />);
    fireEvent.click(await screen.findByRole("button", { name: "Send test e-mail" }));
    expect((await screen.findByRole("alert")).textContent).toContain("not delivered");
    expect(screen.queryByText(/Test delivered through/)).toBeNull();
  });

  it("shows recovery codes only in memory and requires a save acknowledgement", async () => {
    const done = vi.fn(async (_section: SetupSection) => {});
    function Enrollment() {
      const [current, setCurrent] = useState(status());
      return <MfaStep status={current} act={async (task) => { await task(); }}
        done={done} next={async () => {}} reload={async () => {
          const updated = { ...current, mfa_enabled: true };
          setCurrent(updated); return updated;
        }} />;
    }
    vi.mocked(post).mockResolvedValueOnce({ secret: "TEST-ENROLLMENT-SECRET" })
      .mockResolvedValueOnce({ recovery_codes: ["TEST-RECOVERY-ONE", "TEST-RECOVERY-TWO"] });
    render(<Enrollment />);
    fireEvent.click(screen.getByRole("button", { name: "Set up an authenticator" }));
    await screen.findByText("TEST-ENROLLMENT-SECRET");
    fireEvent.change(screen.getByLabelText("Authenticator code"), { target: { value: "123456" } });
    fireEvent.click(screen.getByRole("button", { name: "Enable two-factor sign-in" }));
    expect((await screen.findByLabelText("Recovery codes")).textContent).toContain("TEST-RECOVERY-ONE");
    expect(screen.queryByText("TEST-ENROLLMENT-SECRET")).toBeNull();
    expect(screen.getByRole("button", { name: "Continue securely" })).toHaveProperty("disabled", true);
    fireEvent.click(screen.getByLabelText("I have saved my recovery codes outside this browser."));
    fireEvent.click(screen.getByRole("button", { name: "Continue securely" }));
    await waitFor(() => expect(done).toHaveBeenCalledWith("mfa"));
    expect(localStorage.setItem).not.toHaveBeenCalled();
    expect(sessionStorage.setItem).not.toHaveBeenCalled();
  });

  it("does not turn a partially loaded strategy list into a writable empty draft", async () => {
    vi.mocked(api).mockImplementation((path) => path === "/api/v1/settings"
      ? new Promise<never>(() => {})
      : Promise.resolve(path === "/api/v1/strategies"
        ? [{ name: "trend_following", description: "Follow a sustained price trend." }]
        : { strategies: [] }));
    render(<StrategyStep {...props()} />);
    const checkbox = await screen.findByRole("checkbox", { name: /trend following/ });
    expect(checkbox).toHaveProperty("disabled", true);
    expect(screen.queryByRole("button", { name: "Review strategy changes" })).toBeNull();
    expect(post).not.toHaveBeenCalled();
  });

  it("labels unloaded review data as loading, not as an empty portfolio choice", async () => {
    vi.mocked(api).mockImplementation((path) => path === "/api/v1/settings"
      ? new Promise<never>(() => {})
      : Promise.resolve({ state: "paused", reason: "Finish setup first." }));
    render(<ReviewStep {...props(status({
      connection_saved: true, paper_run_id: 2,
      progress: { mfa: true, broker: false, providers: true, notifications: true, risk: false, strategies: false },
    }))} />);
    expect(await screen.findByText("Loading saved strategies...")).toBeDefined();
    expect(screen.queryByText("None selected")).toBeNull();
    expect(screen.queryByText(/Finish the unfinished steps/)).toBeNull();
    expect(screen.getByRole("button", { name: "Start autopilot" })).toHaveProperty("disabled", true);
    expect(post).not.toHaveBeenCalled();
  });

  it("opens the first-run overview on a fresh install without blocking the steps", async () => {
    render(<SetupPage />);
    const overview = (await screen.findByText("How setup and paper trading work")).closest("details");
    expect(overview?.open).toBe(true);
    expect(within(overview as HTMLElement).getByRole("link", { name: "paper dashboard" })).toBeDefined();
    expect(within(overview as HTMLElement).getByText(/never kept in your browser/)).toBeDefined();
    expect(within(overview as HTMLElement).getByText(/They add no points to\s+the score/)).toBeDefined();
    expect(screen.getByRole("heading", { name: "Account security" })).toBeDefined();
    expect(sessionStorage.setItem).not.toHaveBeenCalled();
  });

  it("collapses the overview once setup has progress", async () => {
    vi.mocked(api).mockResolvedValue(status({ progress: { mfa: true } }));
    render(<SetupPage />);
    const overview = (await screen.findByText("How setup and paper trading work")).closest("details");
    expect(overview?.open).toBe(false);
  });
});
