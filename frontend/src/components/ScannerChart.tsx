import { money } from "@/lib/format";
import type { ScanCandidate } from "@/lib/scanner";

const SERIES = [
  ["close", "Close", "#2563eb"],
  ["sma_20", "SMA 20", "#d97706"],
  ["sma_50", "SMA 50", "#059669"],
  ["sma_200", "SMA 200", "#9333ea"],
] as const;

export function ScannerChart({ bars = [] }: { bars?: ScanCandidate["chart"] }) {
  const values = bars.flatMap((b) => SERIES.map(([key]) => b[key]).filter(
    (v): v is number => typeof v === "number" && Number.isFinite(v),
  ));
  if (!values.length) return <p className="muted">Historical chart unavailable; no price bars.</p>;
  const low = Math.min(...values);
  const high = Math.max(...values);
  const span = high - low || Math.abs(high) * 0.02 || 1;
  const x = (i: number) => 70 + (i / Math.max(1, bars.length - 1)) * 710;
  const y = (v: number) => 225 - ((v - low) / span) * 195;
  return (
    <figure style={{ margin: 0 }}>
      <svg viewBox="0 0 800 270" role="img" aria-label="Historical daily close with 20, 50 and 200 session moving averages" style={{ width: "100%", maxHeight: 340 }}>
        <text x="0" y="30" fill="currentColor" fontSize="12">{money(high)}</text>
        <text x="0" y="225" fill="currentColor" fontSize="12">{money(low)}</text>
        {SERIES.map(([key, label, color]) => {
          let drawing = false;
          const d = bars.map((bar, i) => {
            const value = bar[key];
            if (value == null || !Number.isFinite(value)) {
              drawing = false;
              return "";
            }
            const part = `${drawing ? "L" : "M"}${x(i)},${y(value)}`;
            drawing = true;
            return part;
          }).join(" ");
          return <path key={key} d={d} fill="none" stroke={color} strokeWidth="2"><title>{label}</title></path>;
        })}
        <text x="70" y="260" fill="currentColor" fontSize="12">{bars[0]?.date?.slice(0, 10)}</text>
        <text x="780" y="260" textAnchor="end" fill="currentColor" fontSize="12">{bars.at(-1)?.date?.slice(0, 10)}</text>
      </svg>
      <figcaption className="row small">{SERIES.map(([key, label, color]) => <span key={key} style={{ color }}>{label}</span>)}</figcaption>
      <p className="note">Daily historical bars, not live quotes. Missing averages are not interpolated.</p>
    </figure>
  );
}
