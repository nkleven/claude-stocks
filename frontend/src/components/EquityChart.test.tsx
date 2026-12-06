import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";

afterEach(cleanup);
import { EquityChart } from "./EquityChart";

const points = [
  { ts: "2024-07-08T20:00:00Z", equity: 100_000, cash: 100_000, drawdown_pct: 0 },
  { ts: "2024-07-09T20:00:00Z", equity: 99_000, cash: 50_000, drawdown_pct: 0.01 },
  { ts: "2024-07-10T20:00:00Z", equity: 101_500, cash: 40_000, drawdown_pct: 0 },
];

describe("EquityChart", () => {
  it("says so when there is no data instead of drawing an empty chart", () => {
    render(<EquityChart points={[]} />);
    expect(screen.getByText(/No account snapshots yet/)).toBeTruthy();
  });

  it("draws one line, labels the axis and offers a table view", () => {
    const { container } = render(<EquityChart points={points} />);
    expect(container.querySelectorAll("path")).toHaveLength(1);
    expect(screen.getByRole("img").textContent).toContain("latest $101,500.00");
    expect(screen.getByText("Show as table")).toBeTruthy();
    expect(container.querySelectorAll("tbody tr")).toHaveLength(3);
  });

  it("shows a tooltip for the nearest point on hover", () => {
    const { container } = render(<EquityChart points={points} />);
    const hit = screen.getByTestId("chart-hit");
    hit.getBoundingClientRect = () => ({ left: 0, width: 640, top: 0, height: 220, right: 640, bottom: 220, x: 0, y: 0, toJSON: () => ({}) });
    fireEvent.pointerMove(hit, { clientX: 639, clientY: 50 });
    expect(screen.getByRole("status").textContent).toContain("$101,500.00");
    fireEvent.pointerLeave(hit);
    expect(container.querySelector(".tooltip")).toBeNull();
  });
});
