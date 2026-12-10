import type { EquityPoint } from "@/components/EquityChart";

export interface AutopilotStatus {
  mode: string;
  state: "running" | "paused" | "halted" | "stopped";
  desired_state: "running" | "paused" | "stopped";
  reason: string;
  entries_allowed: boolean;
  exits_allowed: boolean;
  market_clock: { is_open: boolean; timestamp: string; next_open: string | null; next_close: string | null };
  next_job: { kind: string; scheduled_at: string } | null;
  /** Latest record per job kind (absent before the worker has run it). */
  last_runs?: Partial<Record<string, JobRun | null>>;
}

export interface JobRun {
  status: string;
  started_at: string;
  finished_at: string | null;
  error: string | null;
}

export interface OperatorOverview {
  mode: string;
  generated_at: string;
  paper_run: { id: number; label: string; broker: string; started_at: string; simulated: boolean } | null;
  account: {
    as_of: string; equity: number; today_pnl: number | null; total_pnl: number;
    total_return_pct: number | null; spy_return_pct: number | null; excess_return_pct: number | null;
    positions: number; positions_limit: number; open_risk: number | null; open_risk_limit: number;
    open_risk_fraction: number | null; unknown_risk_symbols: string[];
  } | null;
  validation: { days: number; target_days: number; closed_trades: number; target_trades: number; counts_for_validation: boolean };
  equity: EquityPoint[];
  benchmark_synthetic: boolean;
  timeline: { kind: string; scheduled_at: string; status: string; attempts: number; failed_attempts: number; error: string | null }[];
  activity: { id: string; at: string; text: string; kind: string }[];
}
