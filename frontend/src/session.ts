// The console keeps the conversation in this browser so a reload (or a page
// refresh while a new build goes live) restores it instead of starting blank.
// Server records stay authoritative; this is only the local copy.

import type { TaskView } from "./types";

const KEY = "support-ops.session.v1";

/** Keep the stored conversation bounded so it always fits in localStorage. */
export const MAX_STORED_TASKS = 25;

export interface StoredSession {
  userId: string;
  caseId: string;
  thread: TaskView[];
  savedAt: string;
}

function sanitizeTask(value: unknown): TaskView | null {
  if (!value || typeof value !== "object") return null;
  const task = value as Partial<TaskView>;
  if (
    typeof task.task_id !== "string" ||
    typeof task.request !== "string" ||
    typeof task.status !== "string"
  ) {
    return null;
  }
  return {
    ...task,
    final_response: typeof task.final_response === "string" ? task.final_response : "",
    clarification_question: task.clarification_question ?? null,
    worker_results: Array.isArray(task.worker_results) ? task.worker_results : [],
    execution_log: Array.isArray(task.execution_log) ? task.execution_log : [],
    memory_used: Array.isArray(task.memory_used) ? task.memory_used : [],
    approval: task.approval ?? null,
  } as TaskView;
}

export function loadSession(): StoredSession | null {
  try {
    const raw = window.localStorage.getItem(KEY);
    if (!raw) return null;
    const parsed = JSON.parse(raw) as Partial<StoredSession>;
    const thread = Array.isArray(parsed.thread)
      ? (parsed.thread.map(sanitizeTask).filter(Boolean) as TaskView[])
      : [];
    return {
      userId: typeof parsed.userId === "string" && parsed.userId ? parsed.userId : "cust_001",
      caseId: typeof parsed.caseId === "string" ? parsed.caseId : "",
      thread: thread.slice(-MAX_STORED_TASKS),
      savedAt: typeof parsed.savedAt === "string" ? parsed.savedAt : "",
    };
  } catch {
    // Corrupt JSON, private mode or a disabled storage API: start clean.
    return null;
  }
}

export function saveSession(session: StoredSession): void {
  const thread = session.thread.slice(-MAX_STORED_TASKS);
  try {
    window.localStorage.setItem(KEY, JSON.stringify({ ...session, thread }));
    return;
  } catch {
    /* fall through to a smaller copy */
  }
  try {
    // A long execution log can exhaust the quota; keep the transcript itself
    // and let the next Refresh refill the details from the server.
    const slim = thread.map((task) => ({
      task_id: task.task_id,
      thread_id: task.thread_id,
      trace_id: task.trace_id,
      user_id: task.user_id,
      case_id: task.case_id,
      request: task.request,
      status: task.status,
      route: task.route,
      worker: task.worker,
      final_response: task.final_response,
      clarification_question: task.clarification_question,
      pending_approval_id: task.pending_approval_id,
      provider: task.provider,
      step_count: task.step_count,
      max_steps: task.max_steps,
      created_at: task.created_at,
      updated_at: task.updated_at,
      worker_results: [],
      execution_log: [],
      approval: task.approval,
      memory_used: [],
    }));
    window.localStorage.setItem(KEY, JSON.stringify({ ...session, thread: slim }));
  } catch {
    // Storage is full or unavailable; the console still works for this visit.
  }
}

export function clearSession(): void {
  try {
    window.localStorage.removeItem(KEY);
  } catch {
    /* ignore */
  }
}
