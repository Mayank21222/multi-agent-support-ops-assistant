// Types mirror the FastAPI response models in src/support_ops/schemas.py.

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
  queue_backend: string;
  queue_pending: number;
  serverless: boolean;
  eval_providers: string[];
  version: string;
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

export interface TaskView extends TaskRecord {
  worker_results: Record<string, unknown>[];
  execution_log: LogEntry[];
  approval: Approval | null;
  memory_used: Record<string, unknown>[];
}

export interface MemoryFact {
  fact_id: number;
  user_id: string;
  case_id: string | null;
  key: string;
  value: string;
  category: string;
  source_task_id: string | null;
  created_at: string;
  updated_at: string;
}

export interface JobAttempt {
  job_id: string;
  attempt_number: number;
  status: "running" | "succeeded" | "failed";
  error: string | null;
  started_at: string;
  finished_at: string | null;
}

export interface Job {
  job_id: string;
  idempotency_key: string;
  job_type: string;
  payload: Record<string, unknown>;
  status: "pending" | "running" | "succeeded" | "failed" | "dead_letter";
  attempts: number;
  max_attempts: number;
  next_run_at: string;
  last_error: string | null;
  result: Record<string, unknown> | null;
  created_at: string;
  updated_at: string;
  attempts_history: JobAttempt[];
}

export interface EvaluationSummary {
  run_id: string;
  provider_used: string;
  is_llm_evaluation: boolean;
  dataset_task_count: number;
  metrics: Record<string, unknown>;
  report_paths: Record<string, string>;
}
