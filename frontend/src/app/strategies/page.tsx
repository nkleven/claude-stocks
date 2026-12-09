"use client";

import { Badge, DataTable, Loading, Panel } from "@/components/ui";
import { money, num, pct, sessionPeriod, signedMoney } from "@/lib/format";
import type { StrategyPerformance } from "@/lib/types";
import { useApi } from "@/lib/useApi";
import { PaperControls } from "./PaperControls";
import { Term } from "@/components/Term";

interface Strategy { name: string; version: string; description: string; enabled: boolean; timeframes: string[] }
interface Backtest {
  backtest_id: number;
  kind: string;
  status: string;
  strategy: string;
  start_date: string;
  end_date: string;
  initial_capital: number;
  synthetic_data: boolean | null;
  symbols: number;
  metrics: Record<string, number | null> | null;
  verdict: string | null;
}

const m = (b: Backtest, k: string) => b.metrics?.[k] ?? null;

export default function Strategies() {
  const perf = useApi<{ strategies: StrategyPerformance[]; note: string; mode: string }>("/api/v1/trading/performance", 60_000);
  const strategies = useApi<Strategy[]>("/api/v1/strategies");
  const backtests = useApi<Backtest[]>("/api/v1/backtests?limit=50");

  return (
    <div className="stack">
      <div className="page-head"><h1>Strategy performance</h1></div>
      <PaperControls />
      <Panel title={`Realized results (${perf.data?.mode ?? "…"} trading)`}>
        <Loading error={perf.error} loading={perf.loading && !perf.data} />
        <DataTable rows={perf.data?.strategies} rowKey={(x) => x.strategy} empty="No trades yet. This view fills after risk-approved entries fill; after-cost closed-trade evidence is shown above." columns={[
          { key: "s", label: "Strategy", render: (x) => <strong>{x.strategy}</strong> },
          { key: "t", label: "Trades", num: true, render: (x) => x.trades },
          { key: "o", label: "Open", num: true, render: (x) => x.open },
          { key: "c", label: "Closed (priced)", num: true, render: (x) => `${x.closed} (${x.closed_with_price})` },
          { key: "w", label: <Term name="win-rate" />, num: true, render: (x) => x.win_rate === null ? "—" : `${pct(x.win_rate, 0)} of ${x.closed_with_price}` },
          { key: "p", label: "Realized P&L", num: true, render: (x) => signedMoney(x.realized_pnl) },
          { key: "a", label: "Avg per trade", num: true, render: (x) => signedMoney(x.avg_pnl) },
          { key: "r", label: "Exits", wrap: true, render: (x) => Object.entries(x.exit_reasons).map(([k, v]) => `${k.replaceAll("_", " ")} ${v}`).join(", ") || "—" },
        ]} />
        {perf.data && <p className="note">{perf.data.note}</p>}
      </Panel>
      <Panel title="Backtests">
        <Loading error={backtests.error} loading={backtests.loading && !backtests.data} />
        <DataTable rows={backtests.data} rowKey={(x) => x.backtest_id} empty="No stored backtests yet. Historical research is separate from ongoing paper results; see the setup strategy review for the documented baseline." columns={[
          { key: "id", label: "#", num: true, render: (x) => x.backtest_id },
          { key: "s", label: "Strategy", render: (x) => <strong>{x.strategy}</strong> },
          { key: "k", label: "Kind", render: (x) => x.kind.replaceAll("_", " ") },
          { key: "d", label: "Period", render: (x) => sessionPeriod(x.start_date, x.end_date) },
          { key: "data", label: "Data", render: (x) => x.synthetic_data ? <Badge tone="warning">synthetic</Badge> : x.synthetic_data === false ? "market" : "—" },
          { key: "tr", label: "Total return", num: true, render: (x) => pct(m(x, "total_return")) },
          { key: "sh", label: "Sharpe", num: true, render: (x) => num(m(x, "sharpe"), 2) },
          { key: "dd", label: "Max drawdown", num: true, render: (x) => pct(m(x, "max_drawdown")) },
          { key: "n", label: "Trades", num: true, render: (x) => num(m(x, "trades")) },
          { key: "v", label: "Verdict", render: (x) => x.verdict ?? x.status },
          { key: "c", label: "Capital", num: true, render: (x) => money(x.initial_capital, 0) },
        ]} />
        <p className="note">None of the documented strategies passed walk-forward validation. Paper trading gathers evidence; it does not demonstrate profitability. Backtests include estimated costs. Synthetic runs are software fixtures, not market evidence.</p>
      </Panel>
      <Panel title="Strategies">
        <Loading error={strategies.error} />
        <DataTable rows={strategies.data} rowKey={(x) => x.name} columns={[
          { key: "n", label: "Name", render: (x) => <strong>{x.name}</strong> },
          { key: "v", label: "Version", render: (x) => x.version },
          { key: "e", label: "Enabled", render: (x) => x.enabled ? <Badge tone="good">enabled</Badge> : <Badge tone="neutral">disabled</Badge> },
          { key: "tf", label: "Timeframes", render: (x) => x.timeframes.join(", ") },
          { key: "d", label: "Description", wrap: true, render: (x) => x.description },
        ]} />
      </Panel>
    </div>
  );
}
