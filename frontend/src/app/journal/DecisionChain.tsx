"use client";

import { DataTable, Loading, StatusBadge } from "@/components/ui";
import { dateTime, money, num, pct } from "@/lib/format";
import type { DecisionChain as Chain } from "@/lib/operator";
import { useApi } from "@/lib/useApi";

export function DecisionChain({ id, run }: { id: number; run: number }) {
  const q = useApi<Chain>(`/api/v1/operator/journal/${id}?paper_run_id=${run}`, 30_000);
  const d = q.data;
  return <div className="decision-chain stack">
    <Loading error={q.error} loading={q.loading && !d} />
    {d && <>
      <h3>Decision chain for trade #{id}</h3>
      <section><h4>1. Scanner and session watchlist</h4>
        {d.watchlist ? <p>Watchlist #{d.watchlist.id}, session {d.watchlist.session_date}. Scanner run {d.watchlist.scanner_run_id ?? "not used (static selection)"}.</p> : <p>No session watchlist was recorded for this entry.</p>}
        {d.scanner ? <><p>Candidate #{d.scanner.id}, rank {d.scanner.rank}, score {num(d.scanner.score, 1)}. {d.scanner.reason}</p><p>{d.scanner.flags.join(", ")}</p><details><summary>Candidate indicators</summary><pre>{JSON.stringify(d.scanner.indicators, null, 2)}</pre></details></> : <p>No scanner candidate is attached. Static or older entries need not have one.</p>}
      </section>
      <section><h4>2. Strategy signal</h4>
        {d.signal ? <><p>{d.signal.strategy.replaceAll("_", " ")} proposed {d.signal.action} at {dateTime(d.signal.as_of)} using a bar from {dateTime(d.signal.bar_ts)}. {d.signal.reason}</p>
          <p>Confidence {pct(d.signal.confidence)} ({d.signal.confidence_kind}; not necessarily a calibrated probability).</p><details><summary>Signal indicators</summary><pre>{JSON.stringify(d.signal.indicators, null, 2)}</pre></details></> :
          <p>No persisted signal row is available. Recorded reference: {d.signal_reference ?? "missing"}.</p>}
      </section>
      <section><h4>3. Every recorded risk check</h4>
        {!d.risk_decisions.length && <p className="error">No risk decision is attached. This is missing evidence, not an approval.</p>}
        {d.risk_decisions.map((risk) => <article key={risk.id} className="stack">
          <p>Decision #{risk.id} for {risk.intent === "open" ? "entry" : "exit"}: <StatusBadge status={risk.approved ? "approved" : "rejected"} /> {risk.approved_qty} shares, reference {money(risk.reference_price)}, stop {money(risk.stop)}, target {money(risk.target)}. By {risk.actor} at {dateTime(risk.decided_at)}.</p>
          <DataTable rows={risk.checks} rowKey={(row) => row.name} columns={[
            { key: "name", label: "Check", render: (row) => row.name.replaceAll("_", " ") },
            { key: "pass", label: "Result", render: (row) => <StatusBadge status={row.passed ? "passed" : "failed"} /> },
            { key: "values", label: "Recorded values and explanation", wrap: true, render: (row) => <pre>{JSON.stringify(Object.fromEntries(Object.entries(row).filter(([key]) => !["name", "passed"].includes(key))), null, 2)}</pre> },
          ]} />
          <details><summary>Exact portfolio, market, controls and configuration</summary><pre>{JSON.stringify({ portfolio: risk.portfolio, market: risk.market, controls: risk.controls, config_sha256: risk.config_sha256 }, null, 2)}</pre></details>
        </article>)}
      </section>
      <section><h4>4. Orders and observed fills</h4><DataTable rows={d.orders} rowKey={(row) => row.id} columns={[
        { key: "id", label: "Order", render: (row) => `#${row.id} ${row.leg.replaceAll("_", " ")}` },
        { key: "state", label: "State", render: (row) => <StatusBadge status={row.status} /> },
        { key: "fill", label: "Filled", render: (row) => `${num(row.filled_qty)} at ${money(row.filled_avg_price)}` },
        { key: "time", label: "Fill time", render: (row) => dateTime(row.filled_at) },
        { key: "error", label: "Problem", wrap: true, render: (row) => row.error ?? "None recorded" },
      ]} /></section>
      <section><h4>5. Exit</h4><p>{d.trade.status === "closed" ? `${d.trade.exit_reason?.replaceAll("_", " ") ?? "Reason missing"} at ${money(d.trade.exit_price)}, ${dateTime(d.trade.exit_at)}. Fill P&L ${money(d.trade.realized_pnl)}.` : "This trade is still open. The exit reason appears after the broker fill is reconciled."}</p></section>
    </>}
  </div>;
}
