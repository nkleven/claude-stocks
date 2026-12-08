import { describe, expect, it } from "vitest";
import { axisMoney, compactMoney, money, niceTicks, pct, signedMoney } from "./format";

describe("format", () => {
  it("never shows missing values as zero", () => {
    expect(money(null)).toBe("—");
    expect(pct(undefined)).toBe("—");
    expect(signedMoney(Number.NaN)).toBe("—");
  });
  it("formats money and percentages", () => {
    expect(money(1234.5)).toBe("$1,234.50");
    expect(signedMoney(-12.3)).toBe("−$12.30");
    expect(signedMoney(5)).toBe("+$5.00");
    expect(pct(0.0123)).toBe("1.23%");
    expect(compactMoney(105_000)).toBe("$105k");
    expect(compactMoney(1_250_000)).toBe("$1.3M");
  });
  it("labels axis ticks without repeating them", () => {
    expect([99_500, 100_000, 100_500].map((v) => axisMoney(v, 500))).toEqual(["$99.5k", "$100.0k", "$100.5k"]);
    expect(axisMoney(1_200_000, 100_000)).toBe("$1.2M");
    expect(axisMoney(950, 50)).toBe("$950");
  });
  it("makes round ticks that cover the range", () => {
    const t = niceTicks(98_300, 101_700, 4);
    expect(t[0]).toBeLessThanOrEqual(98_300);
    expect(t[t.length - 1]).toBeGreaterThanOrEqual(101_700);
    expect(t).toEqual([98_000, 99_000, 100_000, 101_000, 102_000]);
    expect(niceTicks(100, 100).length).toBeGreaterThan(1);
    const upper = niceTicks(98_300, 101_400);
    expect(upper.at(-1)).toBeGreaterThanOrEqual(101_400);
  });
  it("bounds and pads near-identical equity values instead of adding a sub-ULP step forever", () => {
    const min = 100_000, max = 100_000.00000000001;
    const ticks = niceTicks(min, max);
    expect(ticks.length).toBeGreaterThan(1);
    expect(ticks.length).toBeLessThan(10);
    expect(ticks.every(Number.isFinite)).toBe(true);
    expect(ticks[0]).toBeLessThan(min);
    expect(ticks.at(-1)).toBeGreaterThan(max);
  });
});
