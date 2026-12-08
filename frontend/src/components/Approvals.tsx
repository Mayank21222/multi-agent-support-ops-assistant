import { useCallback, useEffect, useRef, useState } from "react";
import { api } from "../api";
import type { Approval } from "../types";
import { useToast } from "../hooks/useToast";
import {
  Card,
  CopyButton,
  Empty,
  ErrorBanner,
  Notice,
  ListSkeleton,
  Spinner,
  StatusPill,
  money,
  relativeTime,
  timestamp,
} from "./ui";

export default function Approvals({ onDecided, active = true, refreshSignal = 0 }: {
  onDecided?: () => void;
  /** Re-fetch when the tab becomes visible; the panel itself stays mounted. */
  active?: boolean;
  /** Global Refresh counter shared by every tab. */
  refreshSignal?: number;
}) {
  const [pending, setPending] = useState<Approval[]>([]);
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
      setPending(await api<Approval[]>("/approvals/pending"));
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
            decided_by: "console-reviewer",
            note: notes[approval.approval_id] ?? "",
          }),
        },
      );
      setConfirming(null);
      const message =
        decision === "approve"
          ? `Approved ${money(approval.amount_inr)} — task is now ${task.status.replace(/_/g, " ")}.`
          : `Rejected ${approval.approval_id} — no refund was executed.`;
      setFlash(message);
      toast.push(message, "success");
      await load();
      onDecided?.();
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setBusy(null);
    }
  }

  return (
    <Card
      title="Pending approvals"
      subtitle="High-value refunds pause for a human reviewer and never execute without an explicit decision."
      actions={<span className="muted small">{pending.length} waiting</span>}
    >
      <ErrorBanner message={error} />
      {flash && <Notice tone="success">{flash}</Notice>}

      {loading && pending.length === 0 && <ListSkeleton rows={2} />}
      {pending.length === 0 && !loading && (
        <Empty>
          Nothing is waiting for a decision. Send a high-value refund request from the first tab to
          create one.
        </Empty>
      )}

      <div className="approval-list">
        {pending.map((approval) => (
          <article key={approval.approval_id} className="approval">
            <header>
              <div>
                <h3>{money(approval.amount_inr)}</h3>
                <span className="muted small">
                  <code>{approval.approval_id}</code>
                  <CopyButton value={approval.approval_id} label="Copy approval id" />
                  requested{" "}
                  <time dateTime={approval.requested_at} title={timestamp(approval.requested_at)}>
                    {relativeTime(approval.requested_at)}
                  </time>
                </span>
              </div>
              <StatusPill status={approval.status} />
            </header>
            <p className="muted small">
              user {approval.user_id} · case {approval.case_id} · task {approval.task_id} ·{" "}
              {approval.action_type.replace(/_/g, " ")}
            </p>
            <p>{approval.reason}</p>
            <details>
              <summary>Policy context</summary>
              <pre className="json">{JSON.stringify(approval.context, null, 2)}</pre>
            </details>
            <div className="inline-form">
              <input
                value={notes[approval.approval_id] ?? ""}
                onChange={(event) =>
                  setNotes((current) => ({ ...current, [approval.approval_id]: event.target.value }))
                }
                placeholder="Reviewer note (optional)"
                aria-label="Reviewer note"
              />
              {confirming === approval.approval_id ? (
                <>
                  <button
                    className="btn btn-approve"
                    disabled={busy === approval.approval_id}
                    aria-busy={busy === approval.approval_id}
                    onClick={() => void decide(approval, "approve")}
                  >
                    {busy === approval.approval_id ? (
                      <Spinner label="Executing…" />
                    ) : (
                      `Confirm ${money(approval.amount_inr)}`
                    )}
                  </button>
                  <button
                    className="btn"
                    disabled={busy === approval.approval_id}
                    onClick={() => setConfirming(null)}
                  >
                    Cancel
                  </button>
                </>
              ) : (
                <>
                  <button className="btn btn-approve" onClick={() => setConfirming(approval.approval_id)}>
                    Approve…
                  </button>
                  <button
                    className="btn btn-reject"
                    disabled={busy === approval.approval_id}
                    aria-busy={busy === approval.approval_id}
                    onClick={() => void decide(approval, "reject")}
                  >
                    {busy === approval.approval_id ? <Spinner /> : "Reject"}
                  </button>
                </>
              )}
            </div>
          </article>
        ))}
      </div>
    </Card>
  );
}
