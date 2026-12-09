"use client";

import { useEffect, useId, useMemo, useRef, useState } from "react";
import { axisMoney, dateTime, money, niceTicks, pct, shortDate, shortTime } from "@/lib/format";

export interface EquityPoint {
  ts: string;
  equity: number;
  cash?: number | null;
  drawdown_pct?: number | null;
  peak_equity?: number | null;
  benchmark_equity?: number | null;
}

const H = 240;
const M = { top: 12, right: 16, bottom: 28, left: 64 };

export function EquityChart({ points, title = "Account equity", compare = false }: { points: EquityPoint[]; title?: string; compare?: boolean }) {
  const [hover, setHover] = useState<number | null>(null);
  const titleId = useId();
  const box = useRef<HTMLElement>(null);
  const [W, setW] = useState(720);
  const populated = points.length > 0;

  // Draw at the real pixel width so text and strokes keep their size.
  useEffect(() => {
    const el = box.current;
    if (!el || typeof ResizeObserver === "undefined") return;
    const ro = new ResizeObserver(([e]) => setW(Math.max(280, Math.round(e.contentRect.width))));
    ro.observe(el);
    return () => ro.disconnect();
  }, [populated]);

  const geo = useMemo(() => {
    if (points.length === 0) return null;
    const xs = points.map((p) => new Date(p.ts).getTime());
    const ys = points.flatMap((p) => [
      p.equity,
      ...(compare ? [p.benchmark_equity, p.peak_equity].filter((value): value is number => typeof value === "number" && Number.isFinite(value)) : []),
    ]);
    const ticks = niceTicks(Math.min(...ys), Math.max(...ys), 4);
    const y0 = ticks[0];
    const y1 = ticks[ticks.length - 1];
    const x0 = xs[0];
    const x1 = xs[xs.length - 1] === x0 ? x0 + 1 : xs[xs.length - 1];
    const px = (t: number) => M.left + ((t - x0) / (x1 - x0)) * (W - M.left - M.right);
    const py = (v: number) => M.top + (1 - (v - y0) / (y1 - y0)) * (H - M.top - M.bottom);
    const coords = points.map((p, i) => [points.length === 1 ? (M.left + W - M.right) / 2 : px(xs[i]), py(p.equity)]);
    const line = coords.map(([x, y], i) => `${i ? "L" : "M"}${x.toFixed(1)},${y.toFixed(1)}`).join("");
    let gap = true;
    const benchmarkLine = points.map((point, index) => {
      if (point.benchmark_equity == null) { gap = true; return ""; }
      const segment = `${gap ? "M" : "L"}${coords[index][0].toFixed(1)},${py(point.benchmark_equity).toFixed(1)}`;
      gap = false;
      return segment;
    }).join("");
    let peak = points[0].equity;
    const peaks = points.map((point, index) => {
      peak = Math.max(peak, point.equity, point.peak_equity ?? point.equity);
      return [coords[index][0], py(peak)];
    });
    const shade = `${line}${peaks.toReversed().map(([x, y]) => `L${x.toFixed(1)},${y.toFixed(1)}`).join("")}Z`;
    const step = ticks.length > 1 ? ticks[1] - ticks[0] : 1;
    const sameDay = x1 - x0 < 2 * 86_400_000;
    const xTickCount = Math.min(W < 500 ? 3 : 5, points.length);
    const xTicks = Array.from({ length: xTickCount }, (_, i) =>
      Math.round((i * (points.length - 1)) / Math.max(1, xTickCount - 1)),
    ).filter((v, i, a) => a.indexOf(v) === i);
    return { coords, line, benchmarkLine, shade, ticks, py, xTicks, step, sameDay };
  }, [points, W, compare]);

  if (!geo) return <p className="muted">No account snapshots yet: equity appears after the first reconciliation with the broker.</p>;

  const onMove = (e: React.PointerEvent<SVGRectElement>) => {
    const r = e.currentTarget.getBoundingClientRect();
    const x = ((e.clientX - r.left) / r.width) * (W - M.left - M.right) + M.left;
    let best = 0;
    geo.coords.forEach(([cx], i) => {
      if (Math.abs(cx - x) < Math.abs(geo.coords[best][0] - x)) best = i;
    });
    setHover(best);
  };

  const h = hover === null ? null : points[hover];
  const hc = hover === null ? null : geo.coords[hover];

  return (
    <figure className="chart" style={{ margin: 0 }} ref={box}>
      <svg viewBox={`0 0 ${W} ${H}`} width={W} height={H} role="img" aria-labelledby={titleId}>
        <title id={titleId}>{`${title}: ${points.length} points from ${dateTime(points[0].ts)} to ${dateTime(points[points.length - 1].ts)}, latest ${money(points[points.length - 1].equity)}${compare ? `; SPY ${money(points[points.length - 1].benchmark_equity)}. Shading shows the gap below the running equity peak.` : ""}`}</title>
        {compare && <path d={geo.shade} fill="var(--critical)" fillOpacity={0.14} stroke="none" data-testid="drawdown-band" />}
        {geo.ticks.map((t) => (
          <g key={t}>
            <line x1={M.left} x2={W - M.right} y1={geo.py(t)} y2={geo.py(t)} stroke="var(--grid)" strokeWidth={1} />
            <text x={M.left - 8} y={geo.py(t)} dy="0.32em" textAnchor="end" fontSize={11} fill="var(--text-secondary)">
              {axisMoney(t, geo.step)}
            </text>
          </g>
        ))}
        {geo.xTicks.map((i) => (
          <text key={i} x={geo.coords[i][0]} y={H - 8} textAnchor="middle" fontSize={11} fill="var(--text-secondary)">
            {geo.sameDay ? shortTime(points[i].ts) : shortDate(points[i].ts)}
          </text>
        ))}
        <path d={geo.line} fill="none" stroke="var(--series-1)" strokeWidth={2} strokeLinejoin="round" strokeLinecap="round" />
        {compare && geo.benchmarkLine && <path d={geo.benchmarkLine} data-testid="benchmark-line" fill="none" stroke="var(--text-secondary)" strokeWidth={2} strokeDasharray="7 4" strokeLinejoin="round" />}
        {compare && points.map((point, index) => point.benchmark_equity != null && (points.length === 1 || points[index - 1]?.benchmark_equity == null || points[index + 1]?.benchmark_equity == null)
          ? <circle key={`spy-${index}`} cx={geo.coords[index][0]} cy={geo.py(point.benchmark_equity)} r={3} fill="var(--text-secondary)" />
          : null)}
        {points.length === 1 && <circle cx={geo.coords[0][0]} cy={geo.coords[0][1]} r={4} fill="var(--series-1)" />}
        {hc && (
          <g pointerEvents="none">
            <line x1={hc[0]} x2={hc[0]} y1={M.top} y2={H - M.bottom} stroke="var(--text-secondary)" strokeDasharray="3 3" strokeWidth={1} />
            <circle cx={hc[0]} cy={hc[1]} r={5} fill="var(--series-1)" stroke="var(--surface-1)" strokeWidth={2} />
          </g>
        )}
        <rect
          data-testid="chart-hit"
          x={M.left}
          y={M.top}
          width={W - M.left - M.right}
          height={H - M.top - M.bottom}
          fill="transparent"
          onPointerMove={onMove}
          onPointerLeave={() => setHover(null)}
        />
      </svg>
      {h && hc && (
        <div
          className="tooltip"
          role="status"
          style={{
            left: `${(hc[0] / W) * 100}%`,
            top: 0,
            transform: hc[0] > W * 0.6 ? "translateX(calc(-100% - 12px))" : "translateX(12px)",
          }}
        >
          <div><strong>{money(h.equity)}</strong></div>
          {compare && <div>SPY {money(h.benchmark_equity)}</div>}
          <div className="muted">{dateTime(h.ts)}</div>
          {h.drawdown_pct != null && <div className="muted">Drawdown {pct(h.drawdown_pct)}</div>}
        </div>
      )}
      {compare && <figcaption className="muted small">Solid line: paper account. Dashed line: SPY buy-and-hold scaled to the same starting equity. {points.every((point) => point.benchmark_equity == null) && "SPY comparison is unavailable until matching history is stored."}</figcaption>}
      <details>
        <summary>Show as table</summary>
        <div className="table-wrap">
          <table>
            <thead>
              <tr><th scope="col">Time</th><th scope="col" className="num">Equity</th>{compare && <th scope="col" className="num">SPY equivalent</th>}<th scope="col" className="num">Cash</th><th scope="col" className="num">Drawdown</th></tr>
            </thead>
            <tbody>
              {points.map((p, i) => (
                <tr key={i}>
                  <td>{dateTime(p.ts)}</td>
                  <td className="num">{money(p.equity)}</td>
                  {compare && <td className="num">{money(p.benchmark_equity)}</td>}
                  <td className="num">{money(p.cash)}</td>
                  <td className="num">{pct(p.drawdown_pct)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </details>
    </figure>
  );
}
