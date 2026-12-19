import { ApiError } from "@/lib/api";

export type SetupSection = "mfa" | "broker" | "providers" | "notifications" | "risk" | "strategies";

export interface SetupStatus {
  version: number;
  progress: Partial<Record<SetupSection, boolean>>;
  completed_at: string | null;
  mode: string;
  writable: boolean;
  password_change_required: boolean;
  /** A second factor of either kind: a passkey or an authenticator app. */
  mfa_enabled: boolean;
  totp_enabled?: boolean;
  passkeys?: number;
  mfa_required: boolean;
  vault_ready: boolean;
  credential_versions: Record<string, number>;
  broker: string | null;
  connection_saved: boolean;
  simulator_available: boolean;
  paper_run_id: number;
  equity: number | null;
  active_runs: Record<string, number>;
  config_sha256: string;
  data_routing: Record<string, string | null>;
  verified_data_routing: Record<string, string>;
  providers: { name: string; capabilities: string[]; latency: string }[];
  notifications: { enabled: boolean; email_configured: boolean; channels: string[] };
}

export const SETUP_STEPS = [
  "Your password", "Account security", "Paper account", "Market data",
  "Notifications", "Risk profile", "Strategies", "Review and start",
] as const;
export const SETUP_SECTIONS: SetupSection[] = ["mfa", "broker", "providers", "notifications", "risk", "strategies"];
export const SETUP_REASON = "Review and confirm this first-run paper configuration.";

export type SetupStepState = "complete" | "skipped" | "pending";

/** Reflect saved acknowledgements, rather than the step currently being viewed. */
export function setupStepStates(status: SetupStatus): SetupStepState[] {
  const states: SetupStepState[] = [status.password_change_required ? "pending" : "complete"];
  for (const section of SETUP_SECTIONS) {
    if (!(section in status.progress) ||
      (section === "broker" && !status.connection_saved) ||
      (section === "mfa" && status.mfa_required && !status.mfa_enabled)) {
      states.push("pending");
    } else {
      states.push(status.progress[section] ? "skipped" : "complete");
    }
  }
  states.push(status.completed_at ? "complete" : "pending");
  return states;
}

/** What a paper account holds when setup refuses it, as shown for approval to close it. */
export interface NotFlatAccount {
  positions: { symbol: string; qty: number }[];
  position_count: number;
  open_orders: number;
  state_digest: string;
}

/** The account summary from a "paper account is not flat" refusal, if that is what `error` is. */
export function notFlatAccount(error: unknown): NotFlatAccount | undefined {
  if (!(error instanceof ApiError) || error.status !== 409) return undefined;
  const detail = (error.body as { detail?: { code?: unknown; account?: NotFlatAccount } } | null)?.detail;
  return detail && typeof detail === "object" && detail.code === "paper_account_not_flat" ? detail.account : undefined;
}

export function firstIncomplete(status: SetupStatus): number {
  if (status.password_change_required) return 0;
  if (status.mfa_required && !status.mfa_enabled) return 1;
  for (let i = 0; i < SETUP_SECTIONS.length; i++) {
    const section = SETUP_SECTIONS[i];
    if (!(section in status.progress) || (section === "broker" && !status.connection_saved)) return i + 1;
  }
  return 7;
}
