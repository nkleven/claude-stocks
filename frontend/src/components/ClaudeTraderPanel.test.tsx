import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import { ClaudeTraderView, type ClaudeTraderSummary } from "./ClaudeTraderPanel";

afterEach(cleanup);

const base: ClaudeTraderSummary = {
  enabled: true,
  mode: "paper",
  key_configured: true,
  model: "claude-opus-5-5",
  effort: "high",
  cost: { month_to_date_usd: 3.21, monthly_budget_usd: 25, remaining_usd: 21.79, budget_exhausted: false, estimate_note: "Estimated." },
  latest: {
    id: 4, created_at: "2024-07-10T22:00:00Z", for_session: "2024-07-11", status: "ok", reason: "Calm tape.",
    api_called: true, model_used: "claude-opus-5-5", cost_usd: 0.31, actionable: 1, dropped: 1,
    decisions: [
      { symbol: "AAPL", action: "BUY", entry: 100, stop: 96, target: 112, confidence: 0.62, horizon_sessions: 5, reason: "Pullback held the 20-day average.", key_risks: ["earnings next week"] },
      { symbol: "MSFT", action: "HOLD", entry: null, stop: null, target: null, confidence: 0.2, horizon_sessions: 5, reason: "No edge.", key_risks: [] },
    ],
    dropped_decisions: [{ symbol: "NVDA", action: "BUY", why: "stop distance 5.00 ATR outside 0.5-4 ATR" }],
  },
  recent_calls: [{ id: 4, created_at: "2024-07-10T22:00:00Z", for_session: "2024-07-11", status: "ok", reason: "Calm tape.", api_called: true, model_used: "claude-opus-5-5", cost_usd: 0.31, actionable: 1, dropped: 1 }],
  results: { trades: 3, open: 1, closed: 2, wins: 1, losses: 1, win_rate: 0.5, realized_pnl: 42 },
  disclaimer: "Paper only. No promise of profit.",
};

it("shows today's trades with reasons, cost against budget and the win/loss summary", () => {
  render(<ClaudeTraderView data={base} />);
  expect(screen.getByText("Pullback held the 20-day average.")).toBeTruthy();
  expect(screen.queryByText("No edge.")).toBeNull(); // HOLDs are not listed as trades
  expect(screen.getByText(/1 won \/ 1 lost/)).toBeTruthy();
  expect(screen.getByText(/of \$25\.00 budget/)).toBeTruthy();
  expect(screen.getByText(/stop distance 5\.00 ATR/)).toBeTruthy();
  expect(screen.getByText(/No promise of profit/)).toBeTruthy();
});

it("warns outside paper mode and when nothing has been decided", () => {
  render(<ClaudeTraderView data={{ ...base, mode: "live", latest: null, recent_calls: [] }} />);
  expect(screen.getByRole("alert").textContent).toMatch(/refuses to run/);
  expect(screen.getByText(/No decisions yet/)).toBeTruthy();
});
