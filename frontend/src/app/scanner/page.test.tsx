import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { CandidateDetail, ScanCandidate, ScanRun } from "@/lib/scanner";

const mocks = vi.hoisted(() => ({
  api: vi.fn(),
  post: vi.fn(),
  session: { role: "viewer" as "viewer" | "trader" | "admin" },
}));

vi.mock("@/lib/api", async (original) => ({
  ...await original<typeof import("@/lib/api")>(),
  api: mocks.api,
  post: mocks.post,
}));
vi.mock("@/components/Shell", () => ({ useSession: () => mocks.session }));

import Scanner from "./page";

const candidate: ScanCandidate = {
  rank: 1, symbol: "AAA", name: "Alpha", price: 120, score: 85, strategy: "momentum",
  relative_strength: 0.8, volume_ratio: 1.7, expected_return: 0.025, probability_up: 0.61,
  entry: 120, stop: 116, target: 128, risk_reward: 2, holding_sessions: 5,
  bar_ts: "2026-12-04T21:00:00Z", flags: ["delayed_data"], reason: "Trend qualified",
  status: "review_only",
  indicators: { rsi_14: 61.2, adx_14: 33.4 },
  risk: { shares: 12, position_value: 1440, dollar_risk: 48 },
};
const second: ScanCandidate = { ...candidate, rank: 2, symbol: "BBB", name: "Beta", score: 65, price: 90, strategy: "breakout" };
const latest: ScanRun = {
  id: 8, session_date: "2026-12-04", as_of: "2026-12-04T22:00:00Z",
  status: "succeeded", universe_size: 500, eligible_count: 70, candidate_count: 2,
  synthetic_data: false, candidates: [candidate, second], exclusions: { liquidity: 10 },
  audit: { data_kind: "historical", data_freshness: "delayed", universe: { scope: "US equities", complete: true, warnings: [] } },
};
const historical: ScanRun = { ...latest, id: 7, session_date: "2026-12-03", candidates: [{ ...candidate, symbol: "OLD", name: "Old selection" }] };
const detail: CandidateDetail = {
  ...candidate,
  chart: [
    { date: "2026-12-03", close: 118, sma_20: 115, sma_50: null, sma_200: 102 },
    { date: "2026-12-04", close: 120, sma_20: 116, sma_50: null, sma_200: 103 },
  ],
  scoring: { trend: { points: 20, maximum: 25, fraction: 0.8 } },
  risk: { eligible: true, basis: "hypothetical_empty_reference_account", reference_equity: 100000, shares: 100, dollar_risk: 400, risk_pct: 0.004, reasons: [], warnings: ["No portfolio overlap check"], execution_approved: false },
  earnings: { coverage: "unknown", events: [] },
  analysis: { summary: "Rule-based trend summary", kind: "rule_based", ai_summary: null, ai_summary_status: "unavailable_no_validated_narrative_model", limitations: ["Delayed bars"] },
  history: [
    { run_id: 8, session_date: "2026-12-04", rank: 1, score: 85 },
    { run_id: 7, session_date: "2026-12-03", rank: 3, score: 80 },
  ],
};

let run: ScanRun;
let failLatest: string | undefined;
let failDetail: boolean;
let holdLatest: boolean;

beforeEach(() => {
  mocks.session.role = "viewer";
  run = structuredClone(latest);
  failLatest = undefined;
  failDetail = false;
  holdLatest = false;
  mocks.post.mockReset().mockResolvedValue({ ...latest, id: 9 });
  mocks.api.mockReset().mockImplementation(async (path: string) => {
    if (path === "/api/v1/scanner/status") return { market_status: "closed", last_completed_session: "2026-12-04", last_successful_scan: latest, last_run: run, analysis_only: true, execution_enabled: false };
    if (path === "/api/v1/scanner/latest") {
      if (holdLatest) return new Promise(() => {});
      if (failLatest) throw new Error(failLatest);
      return run;
    }
    if (path.includes("/scanner/history?")) return { items: [historical], limit: 20, offset: 0 };
    if (path.includes("/evaluations?")) return { items: [{ symbol: "ILLQ", status: "ineligible", reasons: ["Low liquidity"], flags: [], metrics: {} }], total: 1, limit: 20, offset: 0 };
    if (path.includes("/candidates/")) {
      if (failDetail) throw new Error("Candidate not found (404)");
      return detail;
    }
    if (path === "/api/v1/scanner/runs/7") return historical;
    if (path === "/api/v1/scanner/runs/9") return { ...latest, id: 9 };
    if (path.endsWith("/market-regime")) return { regime: "unknown", details: {}, reasons: ["Insufficient benchmark data"] };
    if (path.endsWith("/config")) return { reference_equity: 100000, top_n: 20, min_score: 60 };
    if (path.endsWith("/performance")) return {
      model_accuracy: { status: "unavailable_no_resolved_predictions", observations: 0, brier_score: null },
      strategy_performance: { status: "unavailable_no_executed_scanner_trades", reason: "Scanner is analysis-only; candidate ranks are not realized returns." },
    };
    if (path.startsWith("/api/v1/backtests")) return [];
    throw new Error(`Unexpected request: ${path}`);
  });
});
afterEach(cleanup);

async function ready() {
  render(<Scanner />);
  await screen.findByRole("button", { name: "AAA" });
}

describe("Daily market scanner", () => {
  it("shows analysis-only provenance, candidates, evaluations and no execution controls", async () => {
    await ready();
    expect(screen.getByRole("heading", { name: "DAILY MARKET SCANNER" })).toBeTruthy();
    expect(screen.getByText("Historical daily analysis - not live")).toBeTruthy();
    expect(screen.getByText(/Freshness: delayed/)).toBeTruthy();
    expect(await screen.findByText("Low liquidity")).toBeTruthy();
    expect(screen.getByText(/Scanner performance unavailable until outcomes resolve/)).toBeTruthy();
    expect(screen.queryByRole("button", { name: /Run daily|buy|sell|order/i })).toBeNull();
    expect(screen.getByText(/Manual scans require the trader or admin role/)).toBeTruthy();
    expect(screen.getByText("SPY trend")).toBeTruthy();
    expect(screen.getByText("VIX daily close")).toBeTruthy();
    expect(screen.getByText(/not exchange-wide breadth/)).toBeTruthy();
    for (const column of ["RSI 14", "ADX 14", "Suggested shares", "Position value", "Dollar risk"]) {
      expect(screen.getByRole("columnheader", { name: column })).toBeTruthy();
    }
  });

  it("sorts and filters real candidates without changing ranks", async () => {
    await ready();
    const table = screen.getByRole("columnheader", { name: "Relative strength" }).closest("table")!;
    fireEvent.change(screen.getByLabelText("Sort by"), { target: { value: "price" } });
    expect(within(table).getAllByRole("row")[1].textContent).toContain("BBB");
    fireEvent.change(screen.getByLabelText("Direction"), { target: { value: "desc" } });
    expect(within(table).getAllByRole("row")[1].textContent).toContain("AAA");
    fireEvent.change(screen.getByLabelText("Minimum score"), { target: { value: "80" } });
    expect(screen.queryByRole("button", { name: "BBB" })).toBeNull();
    fireEvent.change(screen.getByLabelText("Minimum score"), { target: { value: "" } });
    fireEvent.change(screen.getByLabelText("Strategy filter"), { target: { value: "breakout" } });
    expect(screen.queryByRole("button", { name: "AAA" })).toBeNull();
    expect(screen.getByRole("button", { name: "BBB" })).toBeTruthy();
    fireEvent.change(screen.getByLabelText("Symbol or company"), { target: { value: "missing" } });
    expect(screen.getByText("No candidates match these filters.")).toBeTruthy();
  });

  it("loads run-specific detail with chart, score, risk and honest AI and ranking history", async () => {
    await ready();
    fireEvent.click(screen.getByRole("button", { name: "AAA" }));
    await screen.findByText("Rule-based trend summary");
    expect(mocks.api).toHaveBeenCalledWith("/api/v1/scanner/candidates/AAA?run_id=8");
    expect(screen.getByRole("img", { name: /Historical daily close/ })).toBeTruthy();
    expect(screen.getByText("trend")).toBeTruthy();
    expect(screen.getByText(/Warnings: No portfolio overlap check/)).toBeTruthy();
    expect(screen.getByText(/AI summary unavailable: no validated narrative model/)).toBeTruthy();
    expect(screen.getByText(/Historical ranks are not returns/)).toBeTruthy();
    expect(screen.getByText("Improved 2")).toBeTruthy();
    expect(screen.getByText(/Coverage: unknown/)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Close detail" }));
    expect(screen.queryByText("Rule-based trend summary")).toBeNull();
  });

  it("switches to stored historical runs and clears prior candidate detail", async () => {
    await ready();
    fireEvent.click(screen.getByRole("button", { name: "AAA" }));
    await screen.findByText("Rule-based trend summary");
    fireEvent.click(screen.getByRole("button", { name: "View run #7" }));
    await screen.findByRole("button", { name: "OLD" });
    expect(screen.queryByRole("button", { name: "AAA" })).toBeNull();
    expect(screen.queryByText("Rule-based trend summary")).toBeNull();
    expect(mocks.api).toHaveBeenCalledWith("/api/v1/scanner/runs/7");
    fireEvent.change(screen.getByLabelText("From session"), { target: { value: "2026-12-01" } });
    await waitFor(() => expect(mocks.api).toHaveBeenCalledWith(expect.stringContaining("start=2026-12-01")));
  });

  it("makes incomplete, failed and synthetic runs explicit", async () => {
    run = { ...run, status: "partial", synthetic_data: true, error: "Provider coverage incomplete" };
    await ready();
    expect(screen.getByText(/Partial scan: coverage is incomplete/)).toBeTruthy();
    expect(screen.getByText("SYNTHETIC - not market results")).toBeTruthy();
    expect(screen.getByText("Provider coverage incomplete")).toBeTruthy();
    cleanup();
    run = { ...run, status: "failed", error: "Provider unavailable", candidates: [] };
    render(<Scanner />);
    await screen.findByText("Provider unavailable");
    expect(screen.getByText(/Scan failed. Any displayed rows are incomplete/)).toBeTruthy();
  });

  it("handles empty scans and 404s without sample candidates", async () => {
    run = { ...run, candidates: [], candidate_count: 0 };
    render(<Scanner />);
    await screen.findByText("No candidates in this scan.");
    cleanup();
    failLatest = "No stored scan (404)";
    render(<Scanner />);
    await screen.findByText("No stored scan (404)");
    expect(screen.getByText(/A 404 means no stored scan exists/)).toBeTruthy();
    expect(screen.queryByRole("button", { name: "AAA" })).toBeNull();
  });

  it("shows loading and handles missing candidate detail", async () => {
    holdLatest = true;
    render(<Scanner />);
    await screen.findByText(/Scanner performance unavailable/);
    expect(screen.getAllByText("Loading…").length).toBeGreaterThan(0);
    cleanup();
    holdLatest = false;
    failDetail = true;
    await ready();
    fireEvent.click(screen.getByRole("button", { name: "AAA" }));
    await screen.findByText("Candidate not found (404)");
    expect(screen.queryByRole("img")).toBeNull();
  });

  it.each(["trader", "admin"] as const)("allows %s to run analysis with explicit rerun selection", async (role) => {
    mocks.session.role = role;
    await ready();
    fireEvent.click(screen.getByLabelText("Recompute existing daily session"));
    fireEvent.click(screen.getByRole("button", { name: "Run daily analysis" }));
    await screen.findByText("Scan #9: succeeded. No orders were placed.");
    expect(mocks.post).toHaveBeenCalledExactlyOnceWith("/api/v1/scanner/run?rerun=true");
    expect(mocks.api).toHaveBeenCalledWith("/api/v1/scanner/runs/9");
  });

  it("surfaces run failures without claiming completion", async () => {
    mocks.session.role = "trader";
    mocks.post.mockRejectedValue(new Error("Scan service unavailable"));
    await ready();
    fireEvent.click(screen.getByRole("button", { name: "Run daily analysis" }));
    await screen.findByText("Scan service unavailable");
    expect(screen.queryByText(/No orders were placed/)).toBeNull();
    expect((screen.getByRole("button", { name: "Run daily analysis" }) as HTMLButtonElement).disabled).toBe(false);
  });
});
