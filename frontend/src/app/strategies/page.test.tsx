import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

const backtest = {
  backtest_id: 7,
  kind: "walk_forward",
  status: "completed",
  strategy: "momentum",
  start_date: "2025-01-02",
  end_date: "2026-12-04",
  initial_capital: 100_000,
  synthetic_data: false,
  symbols: 5,
  metrics: null,
  verdict: null,
};

vi.mock("@/lib/useApi", () => ({
  useApi: (path: string) => ({
    data: path.startsWith("/api/v1/backtests") ? [backtest] : undefined,
    error: undefined,
    loading: false,
    reload: () => {},
  }),
}));

import Strategies from "./page";

afterEach(cleanup);

describe("Strategies backtests table", () => {
  it("shows the period's real days and both years when it crosses a year", () => {
    render(<Strategies />);
    expect(screen.getByText("Jan 2 2025 – Dec 4 2026")).toBeTruthy();
  });
});
