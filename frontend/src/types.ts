// Types for the data this console consumes, mirroring backend/app/schemas.py.

export type TaskStatus =
  | "running"
  | "waiting_for_approval"
  | "waiting_for_clarification"
  | "completed"
  | "rejected"
  | "failed"
  | "max_steps_exceeded"
  | "out_of_scope";

export interface Health {
  status: string;
  provider: string;
  provider_healthy: boolean;
  database: boolean;
  checkpointer: string;
  checkpointer_healthy?: boolean;
  queue_backend: string;
  queue_pending: number;
  queue_running?: number;
  queue_stale?: number;
  memory_facts?: number;
  serverless: boolean;
  shared_store?: boolean;
  /** local | shared | ephemeral: how long a saved request survives. */
  persistence?: "local" | "shared" | "ephemeral";
  accounts?: number;
  eval_providers: string[];
  auth_mode?: "demo" | "api_key" | "accounts";
  version: string;
}

export interface Account {
  user_id: string;
  email: string;
  display_name: string;
  customer_id: string;
  role: string;
  created_at?: string | null;
  last_login_at?: string | null;
}

export interface Session {
  account: Account;
  token: string;
  expires_at: number;
}

export interface ProfileOption {
  customer_id: string;
  name: string;
  plan: string;
  available: boolean;
}

export interface Approval {
  approval_id: string;
  task_id: string;
  thread_id: string;
  user_id: string;
  case_id: string;
  action_type: string;
  amount_inr: number | null;
  currency: string;
  reason: string;
  context: Record<string, unknown>;
  status: "pending" | "approved" | "rejected";
  requested_at: string;
  expires_at?: string | null;
  resume_token?: string | null;
  decided_at: string | null;
  decided_by: string | null;
  decision_note: string | null;
}

export interface TaskRecord {
  task_id: string;
  thread_id: string;
  trace_id: string;
  user_id: string;
  case_id: string;
  request: string;
  request_preview?: string;
  status: TaskStatus;
  route: string | null;
  worker: string | null;
  final_response: string;
  clarification_question: string | null;
  pending_approval_id: string | null;
  provider: string;
  step_count: number;
  max_steps: number;
  created_at: string;
  updated_at: string;
}

export interface LogEntry {
  ts?: string;
  step?: string | number;
  node?: string;
  event?: string;
  data?: Record<string, unknown>;
  actor?: string;
  action?: string;
  detail?: string;
  [key: string]: unknown;
}

export interface ConversationTurn {
  role: "user" | "assistant" | string;
  content: string;
  /** Set on assistant turns; a clarification is kept as its own bubble. */
  kind?: string;
  ts?: string;
}

export interface TaskView extends TaskRecord {
  worker_results: Record<string, unknown>[];
  execution_log: LogEntry[];
  approval: Approval | null;
  memory_used: Record<string, unknown>[];
  /** Oldest first. Missing on snapshots written by older versions. */
  conversation?: ConversationTurn[];
}
