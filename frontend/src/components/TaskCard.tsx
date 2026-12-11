import { useState } from "react";
import { ApiError, api, replayApprovalDecision } from "../api";
import type { TaskView } from "../types";
import { useToast } from "../hooks/useToast";
import History from "./History";
import Pipeline from "./Pipeline";
import {
  CopyButton,
  ErrorBanner,
  Notice,
  Spinner,
  approvalDeadline,
  money,
  relativeTime,
  statusLabel,
  timestamp,
} from "./ui";

function pretty(value: string | null | undefined): string {
  if (!value) return "—";
  const words = value.replace(/_(worker|agent)$/i, "").replace(/_/g, " ");
  return words.charAt(0).toUpperCase() + words.slice(1);
}

/** Friendly name for who handled the request, without internal route names. */
function ownerLabel(task: TaskView): string {
  if (task.worker === "billing" || task.route === "billing_worker") return "Billing";
  if (task.worker === "technical" || task.route === "technical_worker") return "Technical";
  if (task.worker === "support") return "Support";
  if (task.route === "clarify") return "More detail";
  if (task.route === "respond") return "Direct answer";
  return pretty(task.worker || task.route);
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

  const approval = task.approval;
  const needsApproval = approval?.status === "pending";
  const needsAnswer = task.status === "waiting_for_clarification";
  const deadline = approvalDeadline(approval?.expires_at);
  const expired = deadline?.expired ?? false;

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
      ? "This request was restored from an earlier conversation; "
      : "";
    if (updated.status === "rejected") return `${prefix}The refund was declined; no money was sent.`;
    return `${prefix}Your decision was saved — the request is now ${statusLabel(updated.status).toLowerCase()}.`;
  }

  async function decide(decision: "approve" | "reject") {
    if (!approval) return;
    setBusy(decision);
    setError(null);
    try {
      const updated = await api<TaskView>(`/approvals/${approval.approval_id}/decision`, {
        method: "POST",
        body: JSON.stringify({ decision, decided_by: "Reviewer", note }),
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
          setError(`We could not reopen this request: ${(replayErr as Error).message}`);
          return;
        }
      }
      setError(
        err instanceof ApiError && err.status === 404
          ? "This approval was opened in a different conversation and can no longer be updated. Please send the request again and decide it right away."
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
      toast.push("Answer sent.", "success");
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
              message: `${task.request}\n\nMore detail: ${clarification}`,
              case_id: task.case_id || undefined,
            }),
          });
          setAnswer("");
          toast.push(
            "The earlier conversation had ended, so a new request was created with your answer added.",
            "info",
          );
          onUpdate?.(rebuilt);
          return;
        } catch (rebuildErr) {
          setError(`We could not reopen the original request: ${(rebuildErr as Error).message}`);
          return;
        }
      }
      setError((err as Error).message);
    } finally {
      setContinuing(false);
    }
  }

  return (
    <div className="task">
      <ErrorBanner message={error} />

      {needsAnswer && task.clarification_question && (
        <Notice tone="info">
          <strong>More detail needed.</strong> {task.clarification_question}
          <div className="inline-form">
            <input
              value={answer}
              onChange={(event) => setAnswer(event.target.value)}
              placeholder="Your answer"
              aria-label="Your answer"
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
          <strong>This needs your approval.</strong> A refund of {money(approval.amount_inr)} was
          requested and is waiting for a person to decide.
          <p className="muted">Reason: {approval.reason}</p>
          <p className="muted small">
            Approval number <code>{approval.approval_id}</code> · requested{" "}
            {relativeTime(approval.requested_at)}
            {deadline && (
              <>
                {" · "}
                <span className={deadline.urgent ? "is-urgent" : undefined}>{deadline.label}</span>
              </>
            )}
          </p>
          {deadline && deadline.urgent && (
            <p className="approval-deadline" role="status">
              {deadline.expired
                ? "This approval has expired. Nothing was sent, and it can no longer be decided here."
                : "This approval will expire soon. Decide before then, or the refund will not be sent."}
            </p>
          )}
          <div className="inline-form">
            <input
              value={note}
              onChange={(event) => setNote(event.target.value)}
              placeholder="Add a note (optional)"
              aria-label="Your note"
            />
            {confirming ? (
              <>
                <button
                  className="btn btn-approve"
                  onClick={() => void decide("approve")}
                  disabled={busy !== null || expired}
                  aria-busy={busy === "approve"}
                >
                  {busy === "approve" ? (
                    <Spinner label="Sending…" />
                  ) : (
                    `Confirm ${money(approval.amount_inr)} refund`
                  )}
                </button>
                <button
                  className="btn"
                  onClick={() => setConfirming(false)}
                  disabled={busy !== null || expired}
                >
                  Cancel
                </button>
              </>
            ) : (
              <>
                <button
                  className="btn btn-approve"
                  onClick={() => setConfirming(true)}
                  disabled={busy !== null || expired}
                >
                  Approve…
                </button>
                <button
                  className="btn btn-reject"
                  onClick={() => void decide("reject")}
                  disabled={busy !== null || expired}
                  aria-busy={busy === "reject"}
                >
                  {busy === "reject" ? <Spinner label="Rejecting…" /> : "Reject"}
                </button>
              </>
            )}
          </div>
          {confirming && (
            <p className="small muted">
              Approving sends the refund once and continues the request.
            </p>
          )}
        </Notice>
      )}

      {approval && approval.status !== "pending" && (
        <p className="muted small">
          Approval number <code>{approval.approval_id}</code>{" "}
          {statusLabel(approval.status).toLowerCase()}{" "}
          by {approval.decided_by ?? "a reviewer"}
          {approval.decision_note ? ` — ${approval.decision_note}` : ""}
        </p>
      )}

      <details className="task-details">
        <summary>
          <span>Details</span>
          <span className="details-hint">Handled by {ownerLabel(task)}</span>
        </summary>

        <div className="task-details-body">
          <div className="task-top">
            <span className="muted small">Request number</span>
            <code className="task-id">{task.task_id}</code>
            <CopyButton value={task.task_id} label="Copy request number" />
            <span className="muted small">
              <time dateTime={task.created_at} title={timestamp(task.created_at)}>
                {relativeTime(task.created_at)}
              </time>
            </span>
          </div>

          <Pipeline task={task} />
          <History task={task} />
        </div>
      </details>
    </div>
  );
}
