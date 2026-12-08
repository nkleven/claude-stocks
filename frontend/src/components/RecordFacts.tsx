import { money, num, pct } from "@/lib/format";
import { Term } from "./Term";
import type { TradingTerm } from "@/lib/glossary";

export type Json = string | number | boolean | null | Json[] | { [key: string]: Json };
const TERMS: Record<string, TradingTerm> = {
  drawdown_pct: "drawdown", max_drawdown: "drawdown", max_drawdown_pct: "drawdown",
  expectancy: "expectancy", expectancy_after_costs: "expectancy",
  profit_factor: "profit-factor", win_rate: "win-rate", regime: "regime",
  atr: "atr", brier: "brier", brier_score: "brier", calibration: "calibration",
  open_risk: "open-risk",
};

export function RecordFacts({ value, name = "" }: { value: Json; name?: string }) {
  if (value === null) return <span className="muted">Not recorded</span>;
  if (typeof value === "number") return <>{/amount|equity|cash|pnl|price|cost|expectancy/.test(name) ? money(value) : /pct|rate|drawdown/.test(name) ? pct(value) : num(value, 3)}</>;
  if (typeof value === "boolean") return <>{value ? "Yes" : "No"}</>;
  if (typeof value === "string") return <>{value.replaceAll("_", " ")}</>;
  if (Array.isArray(value)) return value.length ? <ul>{value.map((item, index) => <li key={index}><RecordFacts value={item} name={name} /></li>)}</ul> : <span className="muted">No entries recorded</span>;
  return <dl className="record-facts">{Object.entries(value).map(([key, item]) => <div key={key}><dt>{TERMS[key] ? <Term name={TERMS[key]}>{key.replaceAll("_", " ")}</Term> : key.replaceAll("_", " ")}</dt><dd><RecordFacts value={item} name={key} /></dd></div>)}</dl>;
}
