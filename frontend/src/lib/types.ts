// Response shapes of the backend endpoints the dashboard reads (subset).

export interface Notification {
  id: number;
  kind: string;
  severity: "info" | "warning" | "critical";
  mode: string;
  title: string;
  body: string;
  status: "sent" | "failed" | "suppressed" | "skipped";
  channels: string[];
  reason: string | null;
  created_at: string;
  sent_at: string | null;
}

export interface Trade {
  id: number;
  symbol: string;
  strategy: string | null;
  direction: string;
  status: "open" | "closed";
  qty: number;
  entry_price: number | null;
  entry_at: string | null;
  stop_price: number | null;
  target_price: number | null;
  exit_price: number | null;
  exit_at: string | null;
  exit_reason: string | null;
  realized_pnl: number | null;
}

export interface Order {
  id: number;
  client_order_id: string;
  leg: string;
  strategy: string | null;
  symbol: string;
  side: string;
  intent: string;
  qty: number;
  order_type: string;
  stop_price: number | null;
  limit_price: number | null;
  status: string;
  filled_qty: number;
  filled_avg_price: number | null;
  error: string | null;
  created_at: string;
}

export interface ReconciliationSummary {
  id: number;
  status: string;
  equity: number | null;
  positions_count: number;
  orders_checked: number;
  orders_updated: number;
  discrepancy_count: number;
  halt_triggered: string | null;
  error: string | null;
  triggered_by: string;
  started_at: string;
}

export interface WorkerRun {
  id: number;
  kind: string;
  slot: string;
  status: string;
  summary: Record<string, unknown>;
  error: string | null;
  triggered_by: string;
  started_at: string;
  finished_at: string | null;
}

export interface TradingStatus {
  mode: string;
  broker: string;
  broker_configured: boolean;
  broker_paper: boolean | null;
  open_orders: number;
  unsettled_orders: number;
  open_trades: number;
  latest_reconciliation: ReconciliationSummary | null;
  latest_cycle: WorkerRun | null;
  live_orders_allowed: boolean;
  trading_allowed: boolean;
  note: string;
}

export interface RiskAccount {
  ts: string;
  equity: number;
  cash: number;
  buying_power: number;
  gross_exposure: number;
  positions: number;
  daily_reference_equity: number | null;
  peak_equity: number | null;
  daily_loss_pct: number | null;
  drawdown_pct: number | null;
}

export interface RiskStatus {
  kill_switch: boolean;
  kill_switch_reason: string | null;
  kill_switch_by: string | null;
  kill_switch_at: string | null;
  halted: boolean;
  halt_reason: string | null;
  halted_at: string | null;
  trading_allowed: boolean;
  exits_allowed: boolean;
  account_mode: string;
  account: RiskAccount | null;
  limits: Record<string, unknown>;
  config_sha256: string;
  last_reset_at: string | null;
  last_reset_by: string | null;
}

export interface RiskDecision {
  id: number;
  symbol: string;
  side: string;
  intent: string;
  strategy: string | null;
  reference_price: number;
  requested_qty: number | null;
  approved: boolean;
  approved_qty: number;
  binding_limit: string | null;
  failed: string[];
  halt: string | null;
  decided_at: string;
  actor: string;
}

export interface StrategyPerformance {
  strategy: string;
  trades: number;
  open: number;
  closed: number;
  closed_with_price: number;
  winners: number;
  losers: number;
  realized_pnl: number;
  exit_reasons: Record<string, number>;
  win_rate: number | null;
  avg_pnl: number | null;
}

export interface Model {
  id: number;
  name: string;
  version: number;
  target: string;
  kind: string;
  horizon: number;
  algorithm: string;
  status: string;
  calibrated: boolean;
  validation_passed: boolean;
  primary_metric: string | null;
  skill: number | null;
  synthetic_data: boolean;
  trained_as_of: string;
  promoted_at: string | null;
}
