import type { ReactNode } from "react";

export function Tile({ label, value, sub }: { label: ReactNode; value: ReactNode; sub?: ReactNode }) {
  return (
    <div className="tile">
      <div className="label">{label}</div>
      <div className="value">{value}</div>
      {sub !== undefined && <div className="sub">{sub}</div>}
    </div>
  );
}

export type Tone = "good" | "warning" | "critical" | "neutral";
const ICON: Record<Tone, string> = { good: "✓", warning: "!", critical: "✕", neutral: "•" };

/** Status = icon + label + color, never color alone. */
export function Badge({ tone, children }: { tone: Tone; children: ReactNode }) {
  return (
    <span className={`badge ${tone}`}>
      <span aria-hidden="true">{ICON[tone]}</span>
      {children}
    </span>
  );
}

const TONES: Record<string, Tone> = {
  approved: "good",
  passed: "good",
  fresh: "good",
  active: "good",
  met: "good",
  criteria_met: "neutral",
  stale: "warning",
  missing: "warning",
  insufficient_data: "warning",
  failing: "critical",
  locked: "critical",
  filled: "good",
  sent: "good",
  succeeded: "good",
  done: "good",
  ok: "good",
  closed: "neutral",
  open: "neutral",
  submitted: "neutral",
  partially_filled: "warning",
  pending_submit: "warning",
  unknown: "warning",
  partial: "warning",
  missed: "warning",
  suppressed: "neutral",
  skipped: "neutral",
  discrepancies: "warning",
  warning: "warning",
  info: "neutral",
  running: "neutral",
  canceled: "neutral",
  expired: "neutral",
  not_submitted: "neutral",
  rejected: "critical",
  failed: "critical",
  critical: "critical",
};

export function StatusBadge({ status }: { status: string | null | undefined }) {
  if (!status) return <span className="muted">—</span>;
  return <Badge tone={TONES[status] ?? "neutral"}>{status.replaceAll("_", " ")}</Badge>;
}

export function Panel({ title, actions, children }: { title?: string; actions?: ReactNode; children: ReactNode }) {
  return (
    <section className="panel">
      {(title || actions) && (
        <div className="row" style={{ justifyContent: "space-between", alignItems: "center", marginBottom: 12 }}>
          {title && <h2 style={{ margin: 0 }}>{title}</h2>}
          {actions}
        </div>
      )}
      {children}
    </section>
  );
}

export function Loading({ error, loading }: { error?: string; loading?: boolean }) {
  if (error) return <p className="error" role="alert">{error} <a href="/help#connection">How to recover</a></p>;
  if (loading) return <p className="muted">Loading…</p>;
  return null;
}

export interface Column<T> {
  key: string;
  label: ReactNode;
  render: (row: T) => ReactNode;
  num?: boolean;
  wrap?: boolean;
}

export function DataTable<T>({ rows, columns, empty = "Nothing yet.", rowKey }: {
  rows: T[] | undefined;
  columns: Column<T>[];
  empty?: string;
  rowKey: (row: T) => string | number;
}) {
  if (!rows) return null;
  if (rows.length === 0) return <p className="muted">{empty}</p>;
  return (
    <div className="table-wrap">
      <table>
        <thead>
          <tr>
            {columns.map((c) => (
              <th key={c.key} className={c.num ? "num" : undefined} scope="col">{c.label}</th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rows.map((r) => (
            <tr key={rowKey(r)}>
              {columns.map((c) => (
                <td key={c.key} className={c.num ? "num" : c.wrap ? "wrap" : undefined}>{c.render(r)}</td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
