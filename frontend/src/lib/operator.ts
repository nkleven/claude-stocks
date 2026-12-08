import type { Order, Trade } from "./types";

export interface PaperRun {
  id: number; broker: string; label: string; started_at: string; ended_at: string | null; simulated: boolean;
}
export interface Position {
  symbol: string; qty: number; entry_price: number; market_price: number | null;
  trade_id: number | null; stop: number | null; initial_stop: number | null;
  target: number | null; trailing_stop: number | null; r_multiple: number | null;
  days_held: number | null; protection_verified: boolean;
  closest_price_rule: { rule: string; level: number; distance_pct: number } | null;
  bars: { ts: string; close: number }[];
}
export interface Positions {
  mode: string; paper_run: PaperRun | null; as_of: string | null; positions: Position[]; note: string;
}
export interface Journal {
  mode: string; paper_run: PaperRun | null; runs: PaperRun[]; trades: Trade[];
  has_more: boolean; offset: number; note: string;
}
export interface DecisionChain {
  paper_run: PaperRun; trade: Trade; signal_reference: string | null;
  scanner: { id: number; run_id: number; rank: number; score: number; reason: string; indicators: Record<string, unknown>; flags: string[] } | null;
  watchlist: { id: number; session_date: string; scanner_run_id: number | null } | null;
  signal: { id: number; strategy: string; action: string; as_of: string; bar_ts: string; reason: string; indicators: Record<string, unknown>; confidence: number; confidence_kind: string } | null;
  risk_decisions: {
    id: number; intent: string; approved: boolean; approved_qty: number; reference_price: number;
    stop: number | null; target: number | null; config_sha256: string; actor: string; decided_at: string;
    checks: { name: string; passed: boolean; observed?: unknown; limit?: unknown; detail?: string; [key: string]: unknown }[];
    failed: string[]; portfolio: Record<string, unknown>; market: Record<string, unknown>; controls: Record<string, unknown>;
  }[];
  orders: (Order & { decision_id: number | null; filled_at: string | null })[];
}
export interface OperatorHealth {
  mode: string; database: string; cache: string; paper_run_id: number | null;
  worker: {
    status: string; at: string | null; seconds_since_progress: number | null;
    leader_lock: string; broker_circuit: string | null; cache_backend: string; note: string;
    providers: { name: string; [key: string]: unknown }[] | null;
  };
  providers: { name: string; [key: string]: unknown }[];
  provider_note: string;
  reconciliation: { clean_rate: number | null; sample: number; latest_status: string | null; latest_at: string | null; latest_error: string | null; discrepancies: Record<string, unknown>[] };
  freshness: { symbol: string; latest_bar: string | null; expected_session: string; status: string }[];
  job_failures: { id: number; kind: string; status: string; at: string; error: string | null }[];
}
export interface PaperStrategy {
  strategy: string; configured_enabled: boolean; enabled: boolean; benched: boolean;
  reason: string | null; updated_by: string | null; updated_at: string | null;
  performance: {
    broker: string; category: string; trade_count: number; expectancy_after_costs: number | null;
    win_rate: number | null; profit_factor: number | null; profit_factor_note: string | null;
    max_drawdown_pct: number | null; net_pnl: number; unpriced_closed_trades: number;
  }[];
}
export interface PaperStrategies {
  mode: string; auto_disable_strategy: boolean; min_closed_trades: number; max_drawdown_pct: number;
  strategies: PaperStrategy[]; note: string;
}
