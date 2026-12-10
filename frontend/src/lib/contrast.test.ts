import { readFileSync } from "node:fs";
import { expect, it } from "vitest";

function luminance(hex: string) {
  const channels = hex.match(/../g)!.map((part) => parseInt(part, 16) / 255)
    .map((channel) => channel <= 0.04045 ? channel / 12.92 : ((channel + 0.055) / 1.055) ** 2.4);
  return 0.2126 * channels[0] + 0.7152 * channels[1] + 0.0722 * channels[2];
}
it("keeps normal and status text at WCAG AA contrast in both token palettes", () => {
  const css = readFileSync("src/app/globals.css", "utf8");
  const blocks = [...css.matchAll(/(?:^|\n)(?::root[^{}]*|  :root)\s*\{([^}]+)\}/g)];
  expect(blocks.length).toBeGreaterThanOrEqual(2);
  for (const [, block] of blocks) {
    const colors = Object.fromEntries([...block.matchAll(/--([\w-]+):\s*#([\da-f]{6})/g)].map(([, name, hex]) => [name, luminance(hex)]));
    for (const [fg, bg] of [["text-primary", "surface-1"], ["text-primary", "surface-2"], ["text-secondary", "bg"], ["text-secondary", "surface-1"], ["text-secondary", "surface-2"], ["accent", "surface-1"], ["good", "good-bg"], ["warning", "warning-bg"], ["critical", "critical-bg"], ["on-accent", "accent"], ["on-critical", "critical"]]) {
      expect((Math.max(colors[fg], colors[bg]) + 0.05) / (Math.min(colors[fg], colors[bg]) + 0.05), `${fg} on ${bg}`).toBeGreaterThanOrEqual(4.5);
    }
  }
});
