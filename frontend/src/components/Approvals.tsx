import { useCallback, useEffect, useRef, useState } from "react";
import { api } from "../api";
import type { Approval } from "../types";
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
  money,
  relativeTime,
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
  active = true,
  refreshSignal = 0,
  knownApprovals = [],
}: {
  onDecided?: () => void;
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

  async function decide(approval: Approval, decision: "approve" | "reject") {
    setBusy(approval.approval_id);
    setError(null);
    setFlash(null);
    try {
      const task = await api<{ status: string }>(
        `/approvals/${approval.approval_id}/decision`,
        {
          method: "POST",
          body: JSON.stringify({
            decision,
            decided_by: "Console reviewer",
            note: notes[approval.approval_id] ?? "",
          }),
        },
      );
      setConfirming(null);
      setNotes((current) => {
        const next = { ...current };
        delete next[approval.approval_id];
        return next;
      });
      const message =
        decision === "approve"
          ? `Approved ${money(approval.amount_inr)} — the task is now ${task.status.replace(/_/g, " ")}.`
          : "Rejected — no refund was executed.";
      setFlash(message);
      toast.push(message, "success");
      if (onDecided) onDecided();
      else await load();
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setBusy(null);
    }
  }

  return (
    <Card
      title="Pending approvals"
      subtitle="Refunds over the threshold pause here. Approving executes exactly one refund and resumes the task."
      actions={<span className="muted small">{pending.length} waiting</span>}
    >
      <ErrorBanner message={error} />
      {flash && <Notice tone="success">{flash}</Notice>}

      {loading && pending.length === 0 && <ListSkeleton rows={2} />}
      {pending.length === 0 && !loading && (
        <Empty>
          Nothing is waiting on you. Send the high-value refund example from the{" "}
          <strong>New request</strong> tab to create one.
        </Empty>
      )}

      <div className="approval-list">
        {pending.map((approval) => {
          const context = (approval.context ?? {}) as ApprovalContext;
          const disabled = busy === approval.approval_id;
          return (
            <article key={approval.approval_id} className="approval">
              <header>
                <div>
                  <h3>{money(approval.amount_inr)}</h3>
                  <span className="muted small">
                    <code>{approval.approval_id}</code>
                    <CopyButton value={approval.approval_id} label="Copy approval id" />
                    requested{" "}
                    <time
                      dateTime={approval.requested_at}
                      title={timestamp(approval.requested_at)}
                    >
                      {relativeTime(approval.requested_at)}
                    </time>
                  </span>
                </div>
                <StatusPill status={approval.status} />
              </header>

              <p>{approval.reason}</p>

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
                  <dt>Auto-approval limit</dt>
                  <dd>{money(context.policy_limit_inr)}</dd>
                </div>
              </dl>

              {context.request && (
                <blockquote className="approval-quote">{context.request}</blockquote>
              )}

              <p className="muted small">
                user {approval.user_id} · case {approval.case_id} · task{" "}
                <code>{approval.task_id}</code>
              </p>

              <div className="inline-form">
                <input
                  value={notes[approval.approval_id] ?? ""}
                  onChange={(event) =>
                    setNotes((current) => ({
                      ...current,
                      [approval.approval_id]: event.target.value,
                    }))
                  }
                  placeholder="Reviewer note (optional)"
                  aria-label="Reviewer note"
                />
                {confirming === approval.approval_id ? (
                  <>
                    <button
                      className="btn btn-approve"
                      disabled={disabled}
                      aria-busy={disabled}
                      onClick={() => void decide(approval, "approve")}
                    >
                      {disabled ? (
                        <Spinner label="Executing…" />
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
                      aria-busy={busy === approval.approval_id}
                      onClick={() => void decide(approval, "reject")}
                    >
                      {busy === approval.approval_id ? <Spinner /> : "Reject"}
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
