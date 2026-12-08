"use client";

import Link from "next/link";
import { PositionChart } from "@/components/PositionChart";
import { Term } from "@/components/Term";
import { Badge, Loading, Panel } from "@/components/ui";
import { dateTime, money, num, pct } from "@/lib/format";
import type { Positions } from "@/lib/operator";
import { useApi } from "@/lib/useApi";

export default function PositionsPage() {
  const q = useApi<Positions>("/api/v1/operator/positions", 30_000);
  return <div className="stack">
    <div className="page-head"><div><h1>Positions</h1><p className="muted">{q.data?.paper_run?.label ?? "Current paper run"} · account check {dateTime(q.data?.as_of)}</p></div><Link href="/journal">Read the trade journal</Link></div>
    <Loading error={q.error} loading={q.loading && !q.data} />
    {q.data && !q.data.positions.length && <Panel><p>{q.data.as_of ? "No open positions at the last account check. Positions appear when a risk-approved entry fills." : "No stored account check for this paper run yet. Positions appear after the worker reconciles the connected account."}</p><Link href="/">See the next autopilot job</Link></Panel>}
    <div className="grid cols-2">{q.data?.positions.map((p) => <Panel key={p.symbol} title={`${p.symbol} · ${num(p.qty)} shares`} actions={<Badge tone={p.protection_verified ? "good" : "critical"}>{p.protection_verified ? "stop recorded working" : "protection needs review"}</Badge>}>
      <dl className="position-facts">
        <div><dt>Entry / last mark</dt><dd>{money(p.entry_price)} / {money(p.market_price)}</dd></div>
        <div><dt><Term name="protective-stop">Working stop</Term></dt><dd>{money(p.stop)}</dd></div>
        <div><dt>Target plan</dt><dd>{money(p.target)}</dd></div>
        <div><dt><Term name="trailing-stop">Daily trailing level</Term></dt><dd>{money(p.trailing_stop)}</dd></div>
        <div><dt><Term name="r-multiple" /></dt><dd>{num(p.r_multiple, 2)}R</dd></div>
        <div><dt>Calendar days held</dt><dd>{p.days_held ?? "Unknown"}</dd></div>
      </dl>
      {!p.protection_verified && <p className="error">A working full-quantity protective stop is not confirmed by clean stored evidence. Review broker protection and <Link href="/health">reconciliation</Link> now.</p>}
      <p className="small">Closest recorded price rule: {p.closest_price_rule ? `${p.closest_price_rule.rule} (${pct(p.closest_price_rule.distance_pct)} away).` : "unknown."} Daily regime, earnings, trend or time rules can exit earlier.</p>
      {p.trade_id === null && <p className="note">This position has no unique journal match. Stop plans and holding statistics stay unknown rather than being guessed.</p>}
      <PositionChart position={p} />
      {p.trade_id !== null && <Link href={`/journal?trade=${p.trade_id}`}>Explain trade #{p.trade_id}</Link>}
    </Panel>)}</div>
    {q.data && <p className="note">{q.data.note}</p>}
  </div>;
}
