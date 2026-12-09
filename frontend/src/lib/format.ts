// Formatting. Missing values are shown as "—", never as zero.

const DASH = "—";

export function money(v: number | null | undefined, digits = 2): string {
  if (v === null || v === undefined || !Number.isFinite(v)) return DASH;
  return v.toLocaleString("en-US", {
    style: "currency",
    currency: "USD",
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  });
}

export function signedMoney(v: number | null | undefined): string {
  if (v === null || v === undefined || !Number.isFinite(v)) return DASH;
  return (v > 0 ? "+" : v < 0 ? "−" : "") + money(Math.abs(v));
}

export function pct(v: number | null | undefined, digits = 2): string {
  if (v === null || v === undefined || !Number.isFinite(v)) return DASH;
  return `${(v * 100).toFixed(digits)}%`;
}

export function num(v: number | null | undefined, digits = 0): string {
  if (v === null || v === undefined || !Number.isFinite(v)) return DASH;
  return v.toLocaleString("en-US", { maximumFractionDigits: digits, minimumFractionDigits: digits });
}

export function dateTime(v: string | null | undefined): string {
  if (!v) return DASH;
  const d = new Date(v);
  if (Number.isNaN(d.getTime())) return DASH;
  return d.toLocaleString("en-US", {
    timeZone: "America/New_York",
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  }) + " ET";
}

/** Short ET calendar day of an instant (a timestamp). Not for date-only values: see sessionDate. */
export function shortDate(v: string | Date): string {
  const d = typeof v === "string" ? new Date(v) : v;
  return d.toLocaleDateString("en-US", { timeZone: "America/New_York", month: "short", day: "numeric" });
}

/** Parse a date-only "YYYY-MM-DD" (a session/calendar day, not an instant) into its parts. */
function dateParts(v: string): { y: number; m: number; d: number } | null {
  const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(v.slice(0, 10));
  if (!match) return null;
  const [y, m, d] = [Number(match[1]), Number(match[2]), Number(match[3])];
  const check = new Date(Date.UTC(y, m - 1, d));
  if (check.getUTCFullYear() !== y || check.getUTCMonth() !== m - 1 || check.getUTCDate() !== d) return null;
  return { y, m, d };
}

/**
 * Label a date-only "YYYY-MM-DD" value as that same calendar day ("Jan 2", or "Jan 2 2025"
 * with year), never shifted by any timezone.
 */
export function sessionDate(v: string | null | undefined, opts: { year?: boolean } = {}): string {
  const p = v ? dateParts(v) : null;
  if (!p) return DASH;
  const label = new Date(Date.UTC(p.y, p.m - 1, p.d)).toLocaleDateString("en-US", {
    timeZone: "UTC",
    month: "short",
    day: "numeric",
  });
  return opts.year ? `${label} ${p.y}` : label;
}

/** Date-only period: "Jan 2 – Dec 4 2026" within one year, "Jan 2 2025 – Dec 4 2026" across years. */
export function sessionPeriod(start: string | null | undefined, end: string | null | undefined): string {
  const s = start ? dateParts(start) : null;
  const e = end ? dateParts(end) : null;
  if (s && e && s.y === e.y) return `${sessionDate(start)} – ${sessionDate(end, { year: true })}`;
  return `${sessionDate(start, { year: true })} – ${sessionDate(end, { year: true })}`;
}

/** Compact axis label: $1.2M, $105k, $950. */
export function compactMoney(v: number): string {
  const a = Math.abs(v);
  if (a >= 1e6) return `$${(v / 1e6).toFixed(a >= 1e7 ? 0 : 1)}M`;
  if (a >= 1e4) return `$${(v / 1e3).toFixed(0)}k`;
  if (a >= 1e3) return `$${(v / 1e3).toFixed(1)}k`;
  return `$${v.toFixed(0)}`;
}

/** Round axis ticks covering [min, max]. */
export function niceTicks(min: number, max: number, count = 4): number[] {
  if (!Number.isFinite(min) || !Number.isFinite(max)) return [];
  if (Math.abs(max - min) <= Math.max(1, Math.abs(min), Math.abs(max)) * Number.EPSILON * 16) {
    const pad = Math.abs(min) * 0.01 || 1;
    min -= pad;
    max += pad;
  }
  const raw = (max - min) / count;
  const mag = 10 ** Math.floor(Math.log10(raw));
  const step = [1, 2, 2.5, 5, 10].map((m) => m * mag).find((s) => s >= raw) ?? 10 * mag;
  const first = Math.floor(min / step);
  const last = Math.ceil(max / step);
  return Array.from({ length: last - first + 1 }, (_, index) => (first + index) * step);
}

/** Axis label with just enough precision for the tick step: $100.5k, $101k. */
export function axisMoney(v: number, step: number): string {
  const a = Math.max(Math.abs(v), step);
  const [div, unit] = a >= 1e6 ? [1e6, "M"] : a >= 1e3 ? [1e3, "k"] : [1, ""];
  const digits = Math.min(3, Math.max(0, Math.ceil(-Math.log10(step / div) - 1e-9)));
  return `${v < 0 ? "−" : ""}$${(Math.abs(v) / div).toFixed(digits)}${unit}`;
}

export function shortTime(v: string): string {
  return new Date(v).toLocaleTimeString("en-US", {
    timeZone: "America/New_York",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  });
}
