import { useState } from "react";
import { api } from "../api";
import type { TaskView } from "../types";
import { ErrorBanner, Metric, Notice, StatusPill, money, timestamp } from "./ui";

function Json({ value }: { value: unknown }) {
  return <pre className="json">{JSON.stringify(value, null, 2)}</pre>;
}

export default function TaskCard({ task, onUpdate }: {
  task: TaskView;
  onUpdate?: (task: TaskView) => void;
}) {
  const [note, setNote] = useState("");
  const [busy, setBusy] = useState<"approve" | "reject" | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [answer, setAnswer] = useState("");
  const [continuing, setContinuing] = useState(false);

  const approval = task.approval;

  async function decide(decision: "approve" | "reject") {
    if (!approval) return;
    setBusy(decision);
    setError(null);
    try {
      const updated = await api<TaskView>(`/approvals/${approval.approval_id}/decision`, {
        method: "POST",
        body: JSON.stringify({ decision, decided_by: "console-reviewer", note }),
      });
      onUpdate?.(updated);
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setBusy(null);
    }
  }

  async function continueTask() {
    if (!answer.trim()) return;
    setContinuing(true);
    setError(null);
    try {
      const updated = await api<TaskView>(`/tasks/${task.task_id}/continue`, {
        method: "POST",
        body: JSON.stringify({ message: answer.trim(), user_id: task.user_id }),
      });
      setAnswer("");
      onUpdate?.(updated);
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setContinuing(false);
    }
  }

  return (
    <div className="task">
      <div className="task-top">
        <StatusPill status={task.status} />
        <code className="task-id">{task.task_id}</code>
        <span className="muted small">
          user {task.user_id} · case {task.case_id} · provider {task.provider}
        </span>
      </div>

      <div className="metrics">
        <Metric label="Status" value={task.status.replace(/_/g, " ")} />
        <Metric label="Route" value={task.route ?? "—"} />
        <Metric label="Worker" value={task.worker ?? "—"} />
        <Metric label="Steps" value={`${task.step_count} / ${task.max_steps}`} />
      </div>

      <ErrorBanner message={error} />

      {task.final_response && (
        <div className="answer">
          <h4>Answer</h4>
          <p>{task.final_response}</p>
        </div>
      )}

      {task.clarification_question && (
        <Notice tone="info">
          <strong>Clarification needed.</strong> {task.clarification_question}
          <div className="inline-form">
            <input
              value={answer}
              onChange={(event) => setAnswer(event.target.value)}
              placeholder="Your clarification"
              onKeyDown={(event) => {
                if (event.key === "Enter") void continueTask();
              }}
            />
            <button className="btn btn-primary" onClick={() => void continueTask()} disabled={continuing}>
              {continuing ? "Resuming…" : "Continue"}
            </button>
          </div>
        </Notice>
      )}

      {approval && approval.status === "pending" && (
        <Notice tone="warn">
          <strong>Human approval required</strong> for {money(approval.amount_inr)} ({approval.action_type}).
          <p className="muted">{approval.reason}</p>
          <p className="muted small">
            approval <code>{approval.approval_id}</code> · requested {timestamp(approval.requested_at)}
          </p>
          <div className="inline-form">
            <input
              value={note}
              onChange={(event) => setNote(event.target.value)}
              placeholder="Reviewer note (optional)"
            />
            <button className="btn btn-approve" onClick={() => void decide("approve")} disabled={busy !== null}>
              {busy === "approve" ? "Approving…" : "Approve & execute"}
            </button>
            <button className="btn btn-reject" onClick={() => void decide("reject")} disabled={busy !== null}>
              {busy === "reject" ? "Rejecting…" : "Reject"}
            </button>
          </div>
        </Notice>
      )}

      {approval && approval.status !== "pending" && (
        <p className="muted small">
          Approval <code>{approval.approval_id}</code> {approval.status} by {approval.decided_by ?? "—"}
          {approval.decision_note ? ` — ${approval.decision_note}` : ""}
        </p>
      )}

      {task.worker_results.length > 0 && (
        <details>
          <summary>Worker results ({task.worker_results.length})</summary>
          <Json value={task.worker_results} />
        </details>
      )}

      {task.execution_log.length > 0 && (
        <details>
          <summary>Execution log ({task.execution_log.length})</summary>
          <ol className="log">
            {task.execution_log.map((entry, index) => (
              <li key={index}>
                <code>{String(entry.step ?? "?")}</code> <strong>{String(entry.actor ?? "")}</strong>{" "}
                {String(entry.action ?? "")}: {String(entry.detail ?? "")}
              </li>
            ))}
          </ol>
        </details>
      )}

      {task.memory_used.length > 0 && (
        <details>
          <summary>Memory used ({task.memory_used.length})</summary>
          <Json value={task.memory_used} />
        </details>
      )}
    </div>
  );
}
