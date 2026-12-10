"use client";

import Link from "next/link";
import { useEffect, useState } from "react";
import { EquityChart } from "@/components/EquityChart";
import { FirstSession } from "@/components/FirstSession";
import { useSession } from "@/components/Shell";
import { Badge, Loading, Panel, StatusBadge, Tile } from "@/components/ui";
import { canTrade, post } from "@/lib/api";
import { dateTime, money, pct } from "@/lib/format";
import type { AutopilotStatus, OperatorOverview } from "@/lib/overview";
import { useApi } from "@/lib/useApi";

function jobName(kind: string) {
  return ({
    trading_cycle: "Trading cycle", ingestion: "Price history", market_analysis: "Market analysis",
    daily_report: "Operator report", reconciliation: "Account check", news: "News",
    earnings: "Earnings calendar", instruments: "Tradable instruments",
  } as Record<string, string>)[kind] ?? kind.replaceAll("_", " ");
}

function opensIn(at: string | null, now: number) {
  if (!at) return "The next open is not known.";
  const minutes = Math.ceil((new Date(at).getTime() - now) / 60_000);
  if (minutes <= 0) return "Opening time reached; waiting for the refreshed market clock.";
  return `Opens in ${Math.floor(minutes / 60)}h ${minutes % 60}m (${dateTime(at)}).`;
}

export default function Overview() {
  const session = useSession();
  const state = useApi<AutopilotStatus>("/api/v1/autopilot", 30_000);
  const overview = useApi<OperatorOverview>("/api/v1/autopilot/overview", 30_000);
  const [now, setNow] = useState(Date.now);
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string>();
  const [message, setMessage] = useState<string>();
  useEffect(() => {
    const timer = setInterval(() => setNow(Date.now()), 30_000);
    return () => clearInterval(timer);
  }, []);
  const status = state.data;
  const data = overview.data;
  const account = data?.account;
  const validation = data?.validation;
  const closed = status?.state === "running" && !status.market_clock.is_open;
  const title = closed ? "Market closed" : status?.state ?? "Checking autopilot";
  const resume = status?.desired_state === "paused";
  const next = status?.next_job;
  const nextCycle = data?.timeline.find((job) => job.kind === "trading_cycle" && new Date(job.scheduled_at).getTime() >= now);
  const empty = nextCycle
    ? `No trades or operational alerts yet today. The next trading cycle is scheduled for ${dateTime(nextCycle.scheduled_at)}.`
    : next
      ? `No trades or operational alerts yet today. Next job: ${jobName(next.kind)} at ${dateTime(next.scheduled_at)}.`
      : "No trades yet. After setup, the worker checks each session for fresh data and risk-approved signals.";

  return <div className="stack">
    <div className="page-head"><div><p className="setup-eyebrow">YOUR PAPER TRADING DAY</p><h1>Autopilot</h1>
      <p className="muted small">{data?.paper_run ? `${data.paper_run.label} · ${data.paper_run.broker} · started ${dateTime(data.paper_run.started_at)}` : "Complete setup to start a separately measured paper run."}</p>
    </div><Link href="/config">Review settings</Link></div>
    <Loading error={state.error ?? overview.error} loading={state.loading && !status} />
    <section className="panel autopilot-card" aria-label="Autopilot controls">
      <div className="row" style={{ justifyContent: "space-between", alignItems: "center" }}>
        <div><Badge tone={status?.state === "halted" ? "critical" : status?.state === "running" && !closed ? "good" : "neutral"}><span className="capitalize">{title}</span></Badge>
          <h2 className="autopilot-heading">{closed ? opensIn(status.market_clock.next_open, now) : status?.reason ?? "Reading the saved worker state..."}</h2>
        </div>
        {status?.state === "halted" && <Link href="/risk">Review the halt safely</Link>}
      </div>
      {closed && <p>{status.reason}</p>}
      <p>{next ? <>Next job: <strong>{jobName(next.kind)}</strong> at {dateTime(next.scheduled_at)}.</> : "The next job appears after a paper broker is configured."}</p>
      <p className="muted small">Pause stops new entries, not managed exits or broker protective stops. A schedule is not a promise of an order.</p>
      {status?.mode === "paper" && canTrade(session?.role) && <form className="row" onSubmit={(event) => {
        event.preventDefault(); setBusy(true); setError(undefined); setMessage(undefined);
        void post<AutopilotStatus>(`/api/v1/autopilot/${resume ? "resume" : "pause"}`, { reason: reason.trim() })
          .then((result) => {
            setMessage(`Request recorded: ${result.reason}`); setReason(""); state.reload(); overview.reload();
          })
          .catch((failure: Error) => setError(failure.message))
          .finally(() => setBusy(false));
      }}>
        <label className="setup-field">Reason for {resume ? "resuming" : "pausing"}<input required minLength={3} maxLength={500} value={reason} onChange={(event) => setReason(event.target.value)} placeholder="Briefly explain your decision" /></label>
        <button className="primary" disabled={busy || reason.trim().length < 3 || (resume && status.state === "halted")}>{busy ? "Recording..." : resume ? "Resume entries" : "Pause entries"}</button>
      </form>}
      {status?.mode !== "paper" && status && <p className="note">Read-only: these controls never operate in live mode.</p>}
      {error && <p className="error" role="alert">{error} <Link href="/risk">Review risk controls</Link> before retrying.</p>}
      {message && <p role="status">{message}</p>}
    </section>
    {status && <FirstSession status={status} />}
    <div className="grid tiles">
      <Tile label="Equity" value={money(account?.equity)} sub={account ? `As of ${dateTime(account.as_of)}` : "Appears after the first verified account check"} />
      <Tile label="Today's P&L" value={money(account?.today_pnl)} sub="Equity change from the stored daily reference" />
      <Tile label="Run P&L versus SPY" value={money(account?.total_pnl)} sub={`Run ${pct(account?.total_return_pct)} · SPY ${pct(account?.spy_return_pct)} · gap ${pct(account?.excess_return_pct)}`} />
      <Tile label={<abbr title="Estimated loss to known stops, plus pending entries. Unknown protection conservatively counts full position value. Gaps and costs can increase losses." tabIndex={0}>Open risk / budget</abbr>} value={pct(account?.open_risk_fraction)} sub={`${money(account?.open_risk)} of ${money(account?.open_risk_limit)}`} />
      <Tile label="Open positions" value={account ? `${account.positions} / ${account.positions_limit}` : "—"} sub="Current reconciled account / configured maximum" />
      <Tile label="Paper validation" value={validation?.counts_for_validation ? `${validation.days} / ${validation.target_days} days` : data?.paper_run?.simulated ? "Practice only" : "Not started"} sub={validation ? `${validation.closed_trades} / ${validation.target_trades} closed paper trades${data?.paper_run?.simulated ? "; simulator results do not count" : ""}` : "Progress appears after verified paper snapshots"} />
    </div>
    {account?.open_risk === null && <p className="note">Open risk is unavailable until a clean account check can price the current positions and pending entries. A missing total never means zero risk. Review Trading activity and broker protection.</p>}
    {account?.unknown_risk_symbols.length ? <p className="note">Protection could not be fully priced for {account.unknown_risk_symbols.join(", ")}. Known position values count conservatively; an unpriced total is shown as missing, not zero. Review broker protection.</p> : null}
    <Panel title="Paper equity against SPY">
      <EquityChart points={data?.equity ?? []} compare title="Paper run equity and SPY buy-and-hold" />
      <p className="muted small">First snapshot, then each session&apos;s last account check. Both series start from the first snapshot. SPY uses stored adjusted closes available at each point; missing history is not filled in. Equity change is not cash-flow-adjusted. Shading below the running peak is <abbr title="The fall from a previous equity peak, measured as a percentage of that peak." tabIndex={0}>drawdown</abbr>.</p>
      {data?.benchmark_synthetic && <p className="note">The benchmark uses synthetic test data, not market evidence.</p>}
    </Panel>
    <div className="grid cols-2">
      <Panel title="Today's jobs">
        {!data?.timeline.length ? <p className="muted">Session jobs appear after setup. No trading cycles are scheduled on exchange holidays or weekends.</p> : <ol className="job-timeline" tabIndex={0} aria-label="Current paper run jobs today">{data.timeline.map((job, index) => <li key={`${job.kind}-${job.scheduled_at}-${index}`}>
          <div className="row" style={{ justifyContent: "space-between" }}><strong>{jobName(job.kind)}</strong><StatusBadge status={job.status === "succeeded" ? "done" : job.status} /></div>
          <time dateTime={job.scheduled_at}>{dateTime(job.scheduled_at)}</time>
          {job.attempts > 1 && <span className="muted small"> · {job.attempts} attempts, {job.failed_attempts} failed</span>}
          {job.status === "missed" && <p className="small">No run recorded for this elapsed slot. Check Trading activity and worker health.</p>}
          {job.error && <p className="error small">{job.error}</p>}
        </li>)}</ol>}
      </Panel>
      <Panel title="What happened today">
        {!data?.activity.length ? <p className="muted">{empty}</p> : <ol className="activity-feed">{data.activity.map((item) => <li key={item.id}><StatusBadge status={item.kind === "fill" ? "filled" : item.kind} /><p>{item.text}</p><time className="muted small" dateTime={item.at}>{dateTime(item.at)}</time></li>)}</ol>}
        <Link href="/activity">Read the trading records</Link>
      </Panel>
    </div>
  </div>;
}
