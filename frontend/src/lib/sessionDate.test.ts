import { afterEach, describe, expect, it } from "vitest";
import { sessionDate, sessionPeriod, shortDate } from "./format";

// Node re-reads process.env.TZ on change, so each case runs as if the machine were in that zone.
const ORIGINAL_TZ = process.env.TZ;
afterEach(() => {
  if (ORIGINAL_TZ === undefined) delete process.env.TZ;
  else process.env.TZ = ORIGINAL_TZ;
});

describe.each(["UTC", "America/Los_Angeles", "America/New_York", "Asia/Tokyo"])("date-only values with TZ=%s", (tz) => {
  it("render as the same calendar day", () => {
    process.env.TZ = tz;
    expect(sessionDate("2025-01-02")).toBe("Jan 2");
    expect(sessionDate("2026-12-04", { year: true })).toBe("Dec 4 2026");
    expect(sessionDate("2024-02-29", { year: true })).toBe("Feb 29 2024");
    expect(sessionDate("2025-12-31", { year: true })).toBe("Dec 31 2025");
  });

  it("show both years when a period crosses a year", () => {
    process.env.TZ = tz;
    expect(sessionPeriod("2025-01-02", "2026-12-04")).toBe("Jan 2 2025 – Dec 4 2026");
    expect(sessionPeriod("2025-12-31", "2026-01-02")).toBe("Dec 31 2025 – Jan 2 2026");
  });

  it("keep the compact form within one year", () => {
    process.env.TZ = tz;
    expect(sessionPeriod("2026-01-02", "2026-12-04")).toBe("Jan 2 – Dec 4 2026");
  });
});

describe("sessionDate", () => {
  it("shows a dash for missing or malformed dates instead of guessing", () => {
    expect(sessionDate(null)).toBe("—");
    expect(sessionDate("")).toBe("—");
    expect(sessionDate("not a date")).toBe("—");
    expect(sessionDate("2025-02-30")).toBe("—");
    expect(sessionPeriod("2025-01-02", undefined)).toBe("Jan 2 2025 – —");
  });
});

describe("shortDate", () => {
  it("still formats real timestamps in ET", () => {
    process.env.TZ = "UTC";
    // 02:00 UTC on Jan 3 is still Jan 2 in New York.
    expect(shortDate("2025-01-03T02:00:00Z")).toBe("Jan 2");
  });
});
