import { useCallback, useEffect, useRef, useState } from "react";
import { ApiError, api, replayApprovalDecision } from "../api";
import type { Approval, TaskView } from "../types";
import { useToast } from "../hooks/useToast";
import {
  Card,
  CopyButton,
  Empty,
  ErrorBanner,
  ListSkeleton,
  Notice,
  Spinner,
  StatusPill,
  approvalDeadline,
  money,
  relativeTime,
  statusLabel,
  timestamp,
} from "./ui";

/** The reviewer-facing subset of the approval policy context. */
type ApprovalContext = {
  customer_name?: string;
  invoice?: { invoice_id?: string; amount_inr?: number };
  policy_limit_inr?: number;
  request?: string;
};

export default function Approvals({
  onDecided,
  onTask,
  active = true,
  refreshSignal = 0,
  knownApprovals = [],
}: {
  onDecided?: () => void;
  /** Merge the returned task into the conversation, even if Refresh cannot. */
  onTask?: (task: TaskView) => void;
  /** Re-fetch when the tab becomes visible; the panel itself stays mounted. */
  active?: boolean;
  /** Global Refresh counter shared by every tab. */
  refreshSignal?: number;
  /** Pending approvals already visible in this browser's conversation. */
  knownApprovals?: Approval[];
}) {
  const [pending, setPending] = useState<Approval[]>([]);
  const knownRef = useRef<Approval[]>(knownApprovals);
  knownRef.current = knownApprovals;
  const [notes, setNotes] = useState<Record<string, string>>({});
  const [confirming, setConfirming] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [flash, setFlash] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const toast = useToast();

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const fresh = await api<Approval[]>("/approvals/pending");
      // A partial or cold read must not hide an approval the reviewer can see
      // waiting in the conversation.
      const byId = new Map(fresh.map((approval) => [approval.approval_id, approval]));
      for (const approval of knownRef.current) {
        if (!byId.has(approval.approval_id)) byId.set(approval.approval_id, approval);
      }
      setPending([...byId.values()]);
      setError(null);
    } catch (err) {
      setError((err as Error).message);
      // Even when the list endpoint is unreachable, keep showing approvals
      // this browser already knows about. A cold serverless instance can fail
      // or time out while the conversation is still perfectly valid.
      if (knownRef.current.length > 0) setPending(knownRef.current);
    } finally {
      setLoading(false);
    }
  }, []);

  const seen = useRef<{ active: boolean; signal: number } | null>(null);
  useEffect(() => {
    const last = seen.current;
    const signalChanged = last !== null && last.signal !== refreshSignal;
    seen.current = { active, signal: refreshSignal };
    if (active || signalChanged) void load();
  }, [load, active, refreshSignal]);

  function applyResult(task: TaskView, replayed: boolean, decidedId: string) {
    setConfirming(null);
    // The list is a local cache as well as a server projection. Drop the
    // decided row immediately so a cold server cannot keep showing it.
    setPending((current) => current.filter((item) => item.approval_id !== decidedId));
    setNotes((current) => {
      const next = { ...current };
      delete next[decidedId];
      return next;
    });
    const prefix = replayed
      ? "This request was restored from an earlier conversation; "
      : "";
    const message =
      task.status === "rejected"
        ? `${prefix}Declined — no money was sent.`
        : `${prefix}Decision saved — the request is now ${statusLabel(task.status).toLowerCase()}.`;
    setFlash(message);
    toast.push(message, "success");
    onTask?.(task);
    if (onDecided) onDecided();
    else void load();
  }

  async function decide(approval: Approval, decision: "approve" | "reject") {
    setBusy(approval.approval_id);
    setError(null);
    setFlash(null);
    const note = notes[approval.approval_id] ?? "";
    try {
      const task = await api<TaskView>(`/approvals/${approval.approval_id}/decision`, {
        method: "POST",
        body: JSON.stringify({
          decision,
          decided_by: "Reviewer",
          note,
        }),
      });
      applyResult(task, false, approval.approval_id);
    } catch (err) {
      if (err instanceof ApiError && err.status === 404 && approval.resume_token) {
        try {
          const task = await replayApprovalDecision<TaskView>(
            approval.resume_token,
            decision,
            note,
          );
          applyResult(task, true, approval.approval_id);
          return;
        } catch (replayErr) {
          setError(`We could not reopen this approval: ${(replayErr as Error).message}`);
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

  const expiring = pending
    .map((approval) => ({
      approval,
      deadline: approvalDeadline(approval.expires_at),
    }))
    .filter((item) => item.deadline?.urgent);
  const overdue = expiring.filter((item) => item.deadline?.expired).length;
  const soonest = expiring.find((item) => !item.deadline?.expired)?.deadline;

  return (
    <Card
      title="Approvals waiting for you"
      subtitle="Larger refunds wait here for a person to decide. Approving sends exactly one refund and continues the request."
      actions={<span className="muted small">{pending.length} waiting</span>}
    >
      <ErrorBanner message={error} />
      {flash && <Notice tone="success">{flash}</Notice>}

      {expiring.length > 0 && (
        <Notice tone="warn">
          {overdue > 0 &&
            `${overdue} decision${overdue === 1 ? " has" : "s have"} run out before anyone decided, so no money was sent. Send ${overdue === 1 ? "that request" : "those requests"} again to retry. `}
          {soonest &&
            `${expiring.length - overdue} decision${
              expiring.length - overdue === 1 ? " is" : "s are"
            } close to running out — ${soonest.label}. Decide ${
              expiring.length - overdue === 1 ? "it" : "them"
            } below.`}
        </Notice>
      )}

      {loading && pending.length === 0 && <ListSkeleton rows={2} />}
      {pending.length === 0 && !loading && (
        <Empty>
          Nothing is waiting for you. Try the large-refund example in the{" "}
          <strong>New request</strong> tab to create one.
        </Empty>
      )}

      <div className="approval-list">
        {pending.map((approval) => {
          const context = (approval.context ?? {}) as ApprovalContext;
          const busyNow = busy === approval.approval_id;
          const deadline = approvalDeadline(approval.expires_at);
          const expired = deadline?.expired ?? false;
          const disabled = busyNow || expired;
          return (
            <article key={approval.approval_id} className="approval">
              <header>
                <div className="approval-head-main">
                  <h3>{money(approval.amount_inr)}</h3>
                  <div className="approval-meta muted small">
                    <span className="approval-id">
                      <span className="muted">Approval number</span>{" "}
                      <code>{approval.approval_id}</code>
                      <CopyButton value={approval.approval_id} label="Copy approval number" />
                    </span>
                    <span>
                      requested{" "}
                      <time
                        dateTime={approval.requested_at}
                        title={timestamp(approval.requested_at)}
                      >
                        {relativeTime(approval.requested_at)}
                      </time>
                    </span>
                    {deadline && (
                      <span
                        className={deadline.urgent ? "is-urgent" : undefined}
                        title={timestamp(approval.expires_at)}
                      >
                        {deadline.label}
                      </span>
                    )}
                  </div>
                </div>
                <StatusPill status={approval.status} />
              </header>

              <p>
                <strong>Reason:</strong> {approval.reason}
              </p>

              <dl className="approval-facts">
                <div>
                  <dt>Customer</dt>
                  <dd>{context.customer_name ?? approval.user_id}</dd>
                </div>
                <div>
                  <dt>Invoice</dt>
                  <dd>{context.invoice?.invoice_id ?? "—"}</dd>
                </div>
                <div>
                  <dt>Invoice total</dt>
                  <dd>{money(context.invoice?.amount_inr)}</dd>
                </div>
                <div>
                  <dt>Approval needed over</dt>
                  <dd>{money(context.policy_limit_inr)}</dd>
                </div>
              </dl>

              {context.request && (
                <blockquote className="approval-quote">{context.request}</blockquote>
              )}

              <p className="muted small">
                Customer reference {approval.user_id} · Case {approval.case_id}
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
                  value={notes[approval.approval_id] ?? ""}
                  onChange={(event) =>
                    setNotes((current) => ({
                      ...current,
                      [approval.approval_id]: event.target.value,
                    }))
                  }
                  placeholder="Add a note (optional)"
                  aria-label="Your note"
                />
                {confirming === approval.approval_id ? (
                  <>
                    <button
                      className="btn btn-approve"
                      disabled={disabled}
                      aria-busy={busyNow}
                      onClick={() => void decide(approval, "approve")}
                    >
                      {busyNow ? (
                        <Spinner label="Sending…" />
                      ) : (
                        `Confirm ${money(approval.amount_inr)} refund`
                      )}
                    </button>
                    <button className="btn" disabled={disabled} onClick={() => setConfirming(null)}>
                      Cancel
                    </button>
                  </>
                ) : (
                  <>
                    <button
                      className="btn btn-approve"
                      onClick={() => setConfirming(approval.approval_id)}
                      disabled={disabled}
                    >
                      Approve…
                    </button>
                    <button
                      className="btn btn-reject"
                      disabled={disabled}
                      aria-busy={busyNow}
                      onClick={() => void decide(approval, "reject")}
                    >
                      {busyNow ? <Spinner /> : "Reject"}
                    </button>
                  </>
                )}
              </div>
            </article>
          );
        })}
      </div>
    </Card>
  );
}
