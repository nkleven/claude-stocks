import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import { RecordFacts } from "./RecordFacts";

afterEach(cleanup);
it("keeps dollar drawdown separate from fractional drawdown and does not invent missing evidence", () => {
  render(<RecordFacts value={{ max_drawdown_amount: 250, max_drawdown_pct: 0.025, expectancy_after_costs: null }} />);
  expect(screen.getByText("$250.00")).toBeDefined();
  expect(screen.getByText("2.50%")).toBeDefined();
  expect(screen.getByText("Not recorded")).toBeDefined();
  expect(screen.getByLabelText("Explain Drawdown")).toBeDefined();
});
