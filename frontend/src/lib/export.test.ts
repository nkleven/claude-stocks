import { describe, expect, it } from "vitest";
import { csv } from "./export";

describe("Journal CSV export", () => {
  it("quotes delimiters, newlines and embedded quotes without losing field boundaries", () => {
    expect(csv([['NVDA, "breakout"', "line\nnext", null], ["plain", 2, undefined]]))
      .toBe('"NVDA, ""breakout""","line\nnext",""\r\n"plain","2",""');
  });
  it("neutralizes spreadsheet formulas from recorded text, preserving numeric losses", () => {
    expect(csv([["=formula", " +formula", "\t-formula", "@formula", -12.5]]))
      .toBe('"\'=formula","\' +formula","\'\t-formula","\'@formula","-12.5"');
  });
});
