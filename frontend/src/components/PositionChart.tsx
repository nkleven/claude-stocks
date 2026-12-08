"use client";

import { useId } from "react";
import { money, shortDate } from "@/lib/format";
import type { Position } from "@/lib/operator";

export function PositionChart({ position: p }: { position: Position }) {
  const id = useId();
  if (!p.bars.length) return <p className="muted">The mini chart fills after daily price ingestion. Recorded levels are listed above; missing history is not a flat price.</p>;
  const levels = [
    { label: "Entry", value: p.entry_price, dash: "5 4", color: "var(--text-secondary)" },
    { label: p.stop !== null ? "Working stop" : "Unconfirmed entry-stop plan", value: p.stop ?? p.initial_stop, dash: "2 3", color: "var(--critical)" },
    { label: "Target plan", value: p.target, dash: "9 3", color: "var(--good)" },
    { label: "Daily trailing rule", value: p.trailing_stop, dash: "8 3 2 3", color: "var(--warning)" },
  ].filter((level): level is { label: string; value: number; dash: string; color: string } => level.value !== null);
  const values = [...p.bars.map((bar) => bar.close), ...levels.map((level) => level.value)];
  const low = Math.min(...values), high = Math.max(...values);
  const pad = Math.max((high - low) * 0.1, high * 0.003);
  const y = (value: number) => 133 - (value - low + pad) / (high - low + 2 * pad) * 115;
  const first = Date.parse(p.bars[0].ts), last = Date.parse(p.bars.at(-1)!.ts);
  const x = (ts: string) => 63 + (Date.parse(ts) - first) / Math.max(1, last - first) * 278;
  const path = p.bars.map((bar, index) => `${index ? "L" : "M"}${x(bar.ts)},${y(bar.close)}`).join(" ");
  const tail = p.bars.at(-1)!;
  return <figure className="price-mini">
    <svg viewBox="0 0 360 160" role="img" aria-labelledby={`${id}-title ${id}-description`}>
      <title id={`${id}-title`}>{p.symbol} stored daily closes and recorded levels</title>
      <desc id={`${id}-description`}>Solid price line. Different dashed lines show entry, stop, target and daily trailing levels where known. This is not a current quote. Exact values are in the table.</desc>
      {[low, (low + high) / 2, high].map((value, index) => <g key={index}><line x1="63" x2="341" y1={y(value)} y2={y(value)} stroke="var(--grid)" /><text x="58" y={y(value) + 4} textAnchor="end" fill="var(--text-secondary)" fontSize="11">{money(value)}</text></g>)}
      {levels.map((level) => <line key={level.label} x1="63" x2="341" y1={y(level.value)} y2={y(level.value)} stroke={level.color} strokeDasharray={level.dash} />)}
      <path d={path} fill="none" stroke="var(--accent)" strokeWidth="2" />
      <circle cx={x(tail.ts)} cy={y(tail.close)} r="3" fill="var(--accent)" />
      <text x="63" y="153" fill="var(--text-secondary)" fontSize="11">{shortDate(p.bars[0].ts)}</text>
      <text x="341" y="153" textAnchor="end" fill="var(--text-secondary)" fontSize="11">{shortDate(tail.ts)}</text>
    </svg>
    <figcaption className="small muted">Stored daily closes, not a live quote. {levels.map((level) => `${level.label}: ${money(level.value)}`).join(" · ")}.</figcaption>
    <details><summary>Show daily prices as a table</summary><div className="table-wrap"><table><thead><tr><th>Date</th><th>Close</th></tr></thead><tbody>{p.bars.map((bar) => <tr key={bar.ts}><td>{shortDate(bar.ts)}</td><td>{money(bar.close)}</td></tr>)}</tbody></table></div></details>
  </figure>;
}
