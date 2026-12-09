import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

afterEach(() => { cleanup(); vi.unstubAllGlobals(); });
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

  it("does not bridge missing benchmark history and exposes the drawdown and table", () => {
    render(<EquityChart compare points={points.map((point, index) => ({
      ...point, peak_equity: 102_000, benchmark_equity: index === 1 ? null : 100_000 + index * 1_000,
    }))} />);
    expect(screen.getByTestId("benchmark-line").getAttribute("d")?.match(/M/g)).toHaveLength(2);
    expect(screen.getByTestId("benchmark-line").getAttribute("d")).not.toContain("L");
    expect(screen.getByTestId("drawdown-band")).toBeDefined();
    expect(screen.getByRole("columnheader", { name: "SPY equivalent" })).toBeDefined();
    expect(screen.getByRole("img").textContent).toContain("Shading shows");
  });

  it("starts measuring the chart when asynchronous points replace the empty state", () => {
    const observe = vi.fn();
    vi.stubGlobal("ResizeObserver", class {
      observe = observe;
      disconnect() {}
    });
    const { rerender } = render(<EquityChart points={[]} />);
    expect(observe).not.toHaveBeenCalled();
    rerender(<EquityChart points={points} />);
    expect(observe).toHaveBeenCalledOnce();
  });
  it("renders a fresh flat account despite floating-point SPY normalization differences", () => {
    render(<EquityChart compare points={[{
      ts: points[0].ts, equity: 100_000, benchmark_equity: 100_000.00000000001,
    }]} />);
    expect(screen.getByRole("img").textContent).toContain("$100,000.00");
    expect(screen.getByTestId("benchmark-line").getAttribute("d")).not.toMatch(/NaN|Infinity/);
  });
});
