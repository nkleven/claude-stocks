export interface ScanCandidate {
  rank: number;
  symbol: string;
  name?: string | null;
  price?: number | null;
  score?: number | null;
  strategy?: string | null;
  relative_strength?: number | null;
  volume_ratio?: number | null;
  expected_return?: number | null;
  probability_up?: number | null;
  entry?: number | null;
  stop?: number | null;
  target?: number | null;
  risk_reward?: number | null;
  holding_sessions?: number | null;
  bar_ts?: string | null;
  liquidity?: Record<string, unknown> | null;
  earnings?: {
    next_report_date?: string | null;
    sessions_until?: number | null;
    events?: unknown[];
    coverage?: unknown;
  } | null;
  indicators?: Record<string, number | null>;
  forecast?: {
    horizons?: {
      horizon: number;
      expected_return?: number | null;
      probability_up?: number | null;
      expected_volatility?: number | null;
      probability_adverse?: number | null;
      missing?: unknown;
      complete?: boolean;
      model_ids?: unknown;
    }[];
    features?: unknown;
  };
  flags?: string[];
  reason?: string;
  scoring?: Record<string, { points: number; maximum: number; fraction: number }>;
  risk?: {
    eligible?: boolean;
    basis?: string;
    reference_equity?: number;
    shares?: number;
    position_value?: number;
    dollar_risk?: number;
    risk_pct?: number;
    binding_limit?: string | null;
    reasons?: string[];
    warnings?: string[];
    execution_approved?: false;
    [key: string]: unknown;
  };
  signals?: {
    strategy: string;
    version?: string;
    action?: string;
    qualified?: boolean;
    reason?: string;
    quality_checks?: unknown;
    entry?: number | null;
    stop?: number | null;
    target?: number | null;
  }[];
  chart?: {
    date: string;
    close: number | null;
    volume?: number | null;
    sma_20?: number | null;
    sma_50?: number | null;
    sma_200?: number | null;
  }[];
  analysis?: {
    summary?: string;
    kind?: string;
    ai_summary?: string | null;
    ai_summary_status?: string;
    limitations?: string[];
  };
  status?: "review_only" | "ineligible";
}

export interface ScanRun {
  id: number;
  as_of?: string;
  session_date?: string;
  status: "running" | "succeeded" | "partial" | "failed";
  universe_size?: number;
  eligible_count?: number;
  candidate_count?: number;
  candidates?: ScanCandidate[];
  exclusions?: Record<string, number>;
  regime?: string | Record<string, unknown> | null;
  synthetic_data?: boolean;
  error?: string | null;
  created_at?: string;
  finished_at?: string | null;
  duration_seconds?: number | null;
  audit?: {
    statistics?: unknown;
    universe?: { scope?: string; complete?: boolean; warnings?: string[] };
    data_kind?: string;
    data_freshness?: unknown;
    data_timestamp?: string | null;
    errors?: unknown;
    model_versions?: unknown;
    regime_snapshot?: unknown;
  };
}

export interface ScannerStatus {
  market_status: string;
  data_freshness?: string;
  last_completed_session: string | null;
  last_successful_scan: ScanRun | null;
  last_run: ScanRun | null;
  analysis_only: true;
  execution_enabled: false;
}

export interface CandidateDetail extends ScanCandidate {
  history?: {
    run_id?: number;
    session_date?: string;
    as_of?: string;
    rank?: number | null;
    score?: number | null;
    status?: string;
  }[];
}

export interface Evaluation {
  symbol: string;
  status: string;
  reasons?: string[];
  flags?: string[];
  signals?: unknown[];
  metrics?: Record<string, unknown>;
}
