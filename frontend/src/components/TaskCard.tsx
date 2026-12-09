import { useState } from "react";
import { ApiError, api, replayApprovalDecision } from "../api";
import type { TaskView } from "../types";
import { useToast } from "../hooks/useToast";
import Pipeline from "./Pipeline";
import {
  CopyButton,
  ErrorBanner,
  Notice,
  Spinner,
  money,
  relativeTime,
  timestamp,
} from "./ui";

function Json({ value }: { value: unknown }) {
  return <pre className="json">{JSON.stringify(value, null, 2)}</pre>;
}

function msBetween(from: unknown, to: unknown): number | undefined {
  if (typeof from !== "string" || typeof to !== "string") return undefined;
  const start = new Date(from).getTime();
  const end = new Date(to).getTime();
  if (Number.isNaN(start) || Number.isNaN(end)) return undefined;
  return Math.max(0, end - start);
}

function pretty(value: string | null | undefined): string {
  if (!value) return "—";
  const words = value.replace(/_/g, " ");
  return words.charAt(0).toUpperCase() + words.slice(1);
}

/** Execution-log entries carry free-form `data`; summarise the scalar keys. */
function summarize(data: unknown): string {
  if (!data || typeof data !== "object") return "";
  const parts = Object.entries(data as Record<string, unknown>)
    .filter(([, value]) => ["string", "number", "boolean"].includes(typeof value))
    .map(([key, value]) => `${key}: ${String(value)}`);
  if (parts.length === 0) return "";
  const text = parts.join(" · ");
  return text.length > 170 ? `${text.slice(0, 167)}…` : text;
}

export default function TaskCard({ task, onUpdate }: {
  task: TaskView;
  onUpdate?: (task: TaskView) => void;
}) {
  const toast = useToast();
  const [note, setNote] = useState("");
  const [busy, setBusy] = useState<"approve" | "reject" | null>(null);
  const [confirming, setConfirming] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [answer, setAnswer] = useState("");
  const [continuing, setContinuing] = useState(false);
  const [history, setHistory] = useState<Record<string, unknown> | null>(null);
  const [historyBusy, setHistoryBusy] = useState(false);

  const approval = task.approval;
  const needsApproval = approval?.status === "pending";
  const needsAnswer = task.status === "waiting_for_clarification";

  function finishDecision(updated: TaskView, replayed: boolean) {
    setConfirming(false);
    setNote("");
    toast.push(
      decisionMessage(updated, replayed),
      "success",
    );
    onUpdate?.(updated);
  }

  function decisionMessage(updated: TaskView, replayed: boolean): string {
    const prefix = replayed
      ? "This task was handled by an earlier session; it has been rebuilt and "
      : "";
    if (updated.status === "rejected") return `${prefix}the refund was rejected; nothing was executed.`;
    return `${prefix}the decision was applied — task is now ${updated.status.replace(/_/g, " ")}.`;
  }

  async function decide(decision: "approve" | "reject") {
    if (!approval) return;
    setBusy(decision);
    setError(null);
    try {
      const updated = await api<TaskView>(`/approvals/${approval.approval_id}/decision`, {
        method: "POST",
        body: JSON.stringify({ decision, decided_by: "Console reviewer", note }),
      });
      finishDecision(updated, false);
    } catch (err) {
      // A 404 means this request hit a different serverless instance. The
      // approval carries a signed token, so rebuild the task and apply the
      // same decision through the normal gate instead of showing a raw 404.
      if (err instanceof ApiError && err.status === 404 && approval.resume_token) {
        try {
          const updated = await replayApprovalDecision<TaskView>(
            approval.resume_token,
            decision,
            note,
          );
          finishDecision(updated, true);
          return;
        } catch (replayErr) {
          setError(
            `The server no longer had this task, and rebuilding it failed: ${
              (replayErr as Error).message
            }`,
          );
          return;
        }
      }
      setError(
        err instanceof ApiError && err.status === 404
          ? "This approval belongs to an earlier session and has no recovery token. Re-send the request and decide it in the same session, or run the app with Docker for durable storage."
          : (err as Error).message,
      );
    } finally {
      setBusy(null);
    }
  }

  async function continueTask() {
    if (!answer.trim()) return;
    setContinuing(true);
    setError(null);
    const clarification = answer.trim();
    try {
      const updated = await api<TaskView>(`/tasks/${task.task_id}/continue`, {
        method: "POST",
        body: JSON.stringify({ message: clarification, user_id: task.user_id }),
      });
      setAnswer("");
      toast.push("Clarification sent.", "success");
      onUpdate?.(updated);
    } catch (err) {
      if (err instanceof ApiError && err.status === 404) {
        // The serverless instance that paused this task is gone. A
        // clarification has not executed anything yet, so replaying the
        // original request plus the answer as a new task is safe.
        try {
          const rebuilt = await api<TaskView>("/tasks", {
            method: "POST",
            body: JSON.stringify({
              user_id: task.user_id,
              message: `${task.request}\n\nClarification: ${clarification}`,
              case_id: task.case_id || undefined,
            }),
          });
          setAnswer("");
          toast.push(
            "The earlier session had restarted; a new task was created from the original request and your clarification.",
            "info",
          );
          onUpdate?.(rebuilt);
          return;
        } catch (rebuildErr) {
          setError(
            `The original task is gone and rebuilding it failed: ${(rebuildErr as Error).message}`,
          );
          return;
        }
      }
      setError((err as Error).message);
    } finally {
      setContinuing(false);
    }
  }

  async function loadHistory() {
    if (history) {
      setHistory(null);
      return;
    }
    setHistoryBusy(true);
    try {
      setHistory(await api<Record<string, unknown>>(`/tasks/${task.task_id}/history`));
    } catch (err) {
      setError(
        err instanceof ApiError && err.status === 404
          ? "Detailed event history is not available for this earlier session. The conversation and decision are still valid."
          : (err as Error).message,
      );
    } finally {
      setHistoryBusy(false);
    }
  }

  return (
    <div className="task">
      <ErrorBanner message={error} />

      {needsAnswer && task.clarification_question && (
        <Notice tone="info">
          <strong>Clarification needed.</strong> {task.clarification_question}
          <div className="inline-form">
            <input
              value={answer}
              onChange={(event) => setAnswer(event.target.value)}
              placeholder="Your clarification"
              aria-label="Your clarification"
              onKeyDown={(event) => {
                if (event.key === "Enter") void continueTask();
              }}
            />
            <button
              className="btn btn-primary"
              onClick={() => void continueTask()}
              disabled={continuing || !answer.trim()}
              aria-busy={continuing}
            >
              {continuing ? <Spinner label="Resuming…" /> : "Continue"}
            </button>
          </div>
        </Notice>
      )}

      {needsApproval && approval && (
        <Notice tone="warn">
          <strong>Human approval required</strong> for {money(approval.amount_inr)} (
          {approval.action_type.replace(/_/g, " ")}).
          <p className="muted">{approval.reason}</p>
          <p className="muted small">
            approval <code>{approval.approval_id}</code> · requested{" "}
            {relativeTime(approval.requested_at)}
          </p>
          <div className="inline-form">
            <input
              value={note}
              onChange={(event) => setNote(event.target.value)}
              placeholder="Reviewer note (optional)"
              aria-label="Reviewer note"
            />
            {confirming ? (
              <>
                <button
                  className="btn btn-approve"
                  onClick={() => void decide("approve")}
                  disabled={busy !== null}
                  aria-busy={busy === "approve"}
                >
                  {busy === "approve" ? (
                    <Spinner label="Executing…" />
                  ) : (
                    `Confirm ${money(approval.amount_inr)} refund`
                  )}
                </button>
                <button className="btn" onClick={() => setConfirming(false)} disabled={busy !== null}>
                  Cancel
                </button>
              </>
            ) : (
              <>
                <button
                  className="btn btn-approve"
                  onClick={() => setConfirming(true)}
                  disabled={busy !== null}
                >
                  Approve…
                </button>
                <button
                  className="btn btn-reject"
                  onClick={() => void decide("reject")}
                  disabled={busy !== null}
                  aria-busy={busy === "reject"}
                >
                  {busy === "reject" ? <Spinner label="Rejecting…" /> : "Reject"}
                </button>
              </>
            )}
          </div>
          {confirming && (
            <p className="small muted">
              Approving executes the refund in the synthetic sandbox and resumes the graph.
            </p>
          )}
        </Notice>
      )}

      {approval && approval.status !== "pending" && (
        <p className="muted small">
          Approval <code>{approval.approval_id}</code> {approval.status} by{" "}
          {approval.decided_by ?? "—"}
          {approval.decision_note ? ` — ${approval.decision_note}` : ""}
        </p>
      )}

      <details className="task-details">
        <summary>
          <span>Details</span>
          <span className="details-hint">
            {task.worker ? pretty(task.worker).replace(/worker/i, "agent") : pretty(task.route)} ·{" "}
            {task.step_count} of {task.max_steps} steps
          </span>
        </summary>

        <div className="task-details-body">
          <div className="task-top">
            <code className="task-id">{task.task_id}</code>
            <CopyButton value={task.task_id} label="Copy task id" />
            <span className="muted small">
              <time dateTime={task.created_at} title={timestamp(task.created_at)}>
                {relativeTime(task.created_at)}
              </time>
            </span>
          </div>

          <Pipeline task={task} />

          {task.execution_log.length > 0 && (
            <section className="task-log">
              <h4>Execution log ({task.execution_log.length} steps)</h4>
              <p className="muted small log-context">
                user <code>{task.user_id}</code> · case <code>{task.case_id || "—"}</code> ·
                provider <code>{task.provider}</code>
              </p>
              <ol className="timeline">
                {task.execution_log.map((entry, index) => {
                  const node = String(entry.node ?? entry.actor ?? "system");
                  const event = String(entry.event ?? entry.action ?? "").replace(/_/g, " ");
                  const detail =
                    summarize(entry.data) || (entry.detail ? String(entry.detail) : "");
                  const when = typeof entry.ts === "string" ? new Date(entry.ts) : null;
                  const previous = index > 0 ? task.execution_log[index - 1].ts : undefined;
                  const delta = previous !== undefined ? msBetween(previous, entry.ts) : undefined;
                  return (
                    <li key={index}>
                      <span
                        className="timeline-step"
                        title={entry.step !== undefined ? `workflow step ${entry.step}` : undefined}
                      >
                        {index + 1}
                      </span>
                      <div>
                        <div className="timeline-line">
                          <span className="timeline-actor">{node}</span>
                          {event && <span className="timeline-event">{event}</span>}
                          {delta !== undefined && delta > 0 && (
                            <span className="timeline-delta">+{delta} ms</span>
                          )}
                          {when && !Number.isNaN(when.getTime()) && (
                            <time className="timeline-ts" dateTime={entry.ts}>
                              {when.toLocaleTimeString()}
                            </time>
                          )}
                        </div>
                        {detail && <span className="timeline-detail">{detail}</span>}
                      </div>
                    </li>
                  );
                })}
              </ol>
            </section>
          )}

          <details className="dev-details">
            <summary>Developer details</summary>
            <p className="muted small">
              Raw agent output, the memory facts this task used, and the persisted event history.
            </p>
            <h4>Agent results</h4>
            {task.worker_results.length > 0 ? (
              <Json value={task.worker_results} />
            ) : (
              <p className="muted small">No agent output recorded.</p>
            )}
            <h4>Memory used</h4>
            {task.memory_used.length > 0 ? (
              <Json value={task.memory_used} />
            ) : (
              <p className="muted small">No saved facts were needed.</p>
            )}
            <div className="form-actions">
              <button
                className="btn btn-quiet"
                onClick={() => void loadHistory()}
                disabled={historyBusy}
                aria-expanded={Boolean(history)}
              >
                {historyBusy
                  ? "Loading history…"
                  : history
                    ? "Hide event history"
                    : "Load event history"}
              </button>
            </div>
            {history && <Json value={history} />}
          </details>
        </div>
      </details>
    </div>
  );
}
