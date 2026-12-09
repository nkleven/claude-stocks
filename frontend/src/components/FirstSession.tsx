import { dateTime } from "@/lib/format";
import type { AutopilotStatus, JobRun } from "@/lib/overview";
import { Badge, type Tone } from "./ui";

interface Item { label: string; tone: Tone; state: string; detail: string }

function job(run: JobRun | null | undefined, labels: { done: string; waiting: string; failed: string; partial: string }): Omit<Item, "label"> {
  if (!run) return { tone: "neutral", state: "Waiting", detail: labels.waiting };
  if (run.status === "succeeded" || run.status === "ok")
    return { tone: "good", state: "Done", detail: `${labels.done} ${dateTime(run.finished_at ?? run.started_at)}.` };
  if (run.status === "running") return { tone: "neutral", state: "Running", detail: "In progress now." };
  if (run.status === "partial" || run.status === "discrepancies")
    return { tone: "warning", state: "Partly done", detail: labels.partial };
  return { tone: "critical", state: "Failed", detail: `${labels.failed}${run.error ? ` Error: ${run.error}` : ""}` };
}

/**
 * Until the first trading cycle has completed, say what the next session still needs.
 * Nothing here is a promise of a trade; it only reads the recorded worker jobs.
 */
export function FirstSession({ status }: { status: AutopilotStatus }) {
  const runs = status.last_runs;
  if (status.mode !== "paper" || !runs || runs.trading_cycle?.status === "succeeded") return null;
  const autopilot: Omit<Item, "label"> =
    status.state === "running" ? { tone: "good", state: "Running", detail: "Entries are allowed once the market opens." }
      : status.state === "halted" ? { tone: "critical", state: "Halted", detail: status.reason }
        : { tone: "warning", state: status.state === "paused" ? "Paused" : "Not running", detail: status.reason };
  const open = status.market_clock.is_open;
  const items: Item[] = [
    { label: "Autopilot", ...autopilot },
    { label: "Paper account check", ...job(runs.reconciliation, {
      done: "Alpaca paper account reconciled", waiting: "Runs within a minute of the worker starting.",
      partial: "The account check found differences; review Trading activity.",
      failed: "The paper account could not be checked; it is retried automatically.",
    }) },
    { label: "Price history", ...job(runs.ingestion, {
      done: "Daily bars stored", waiting: "Downloaded automatically when the latest session is missing (the first download takes a few minutes), otherwise at 17:00 New York time.",
      partial: "Some symbols are missing data; entries skip them until they are repaired.",
      failed: "The download failed and is retried every 5 minutes. Check the market-data keys in Connections.",
    }) },
    { label: "Daily scan", ...job(runs.market_analysis, {
      done: "Scan and market regime recorded", waiting: "Runs after price history. Without a scan, the next session uses the configured stock list.",
      partial: "The scan finished with gaps; the next session may use the configured stock list.",
      failed: "The scan failed. The next session uses the configured stock list; see Daily scanner.",
    }) },
    {
      label: "First trading cycle", tone: "neutral", state: open ? "Market open" : "Scheduled",
      detail: open
        ? "Cycles run every 15 minutes inside the trading window (09:45 to 15:45 New York time)."
        : status.market_clock.next_open
          ? `The market opens ${dateTime(status.market_clock.next_open)}; the first cycle runs at the start of the trading window.`
          : "The next market open is not known yet.",
    },
  ];
  return <section className="panel" aria-labelledby="first-session-heading">
    <h2 id="first-session-heading">Getting ready for the first paper session</h2>
    <dl className="setup-limits">{items.map((item) => <div key={item.label}>
      <dt><strong>{item.label}</strong><br /><span className="muted small">{item.detail}</span></dt>
      <dd><Badge tone={item.tone}>{item.state}</Badge></dd>
    </div>)}</dl>
    <p className="muted small">An entry needs both a strategy signal and risk-engine approval. Several quiet days are normal;
      this checklist is not a promise of a trade. It disappears after the first completed trading cycle.</p>
  </section>;
}
