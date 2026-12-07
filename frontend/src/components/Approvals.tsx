import { useCallback, useEffect, useState } from "react";
import { api } from "../api";
import type { Approval, TaskView } from "../types";
import { Card, Empty, ErrorBanner, Notice, StatusPill, money, timestamp } from "./ui";

export default function Approvals() {
  const [pending, setPending] = useState<Approval[]>([]);
  const [notes, setNotes] = useState<Record<string, string>>({});
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [flash, setFlash] = useState<string | null>(null);

  const load = useCallback(async () => {
    try {
      setPending(await api<Approval[]>("/approvals/pending"));
      setError(null);
    } catch (err) {
      setError((err as Error).message);
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  async function decide(approval: Approval, decision: "approve" | "reject") {
    setBusy(approval.approval_id);
    setError(null);
    setFlash(null);
    try {
      const task = await api<TaskView>(`/approvals/${approval.approval_id}/decision`, {
        method: "POST",
        body: JSON.stringify({
          decision,
          decided_by: "console-reviewer",
          note: notes[approval.approval_id] ?? "",
        }),
      });
      setFlash(
        decision === "approve"
          ? `Approved ${approval.approval_id} — workflow resumed, task is now ${task.status}.`
          : `Rejected ${approval.approval_id} — no refund was executed.`,
      );
      await load();
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setBusy(null);
    }
  }

  return (
    <Card
      title="Pending approvals"
      subtitle="High-value refunds stop at a LangGraph interrupt() and never execute without a reviewer decision."
      actions={
        <button className="btn" onClick={() => void load()}>
          Refresh
        </button>
      }
    >
      <ErrorBanner message={error} />
      {flash && <Notice tone="success">{flash}</Notice>}

      {pending.length === 0 && <Empty>No pending approvals.</Empty>}

      <div className="approval-list">
        {pending.map((approval) => (
          <article key={approval.approval_id} className="approval">
            <header>
              <div>
                <h3>{money(approval.amount_inr)}</h3>
                <code className="small">{approval.approval_id}</code>
              </div>
              <StatusPill status={approval.status} />
            </header>
            <p className="muted small">
              user {approval.user_id} · case {approval.case_id} · task {approval.task_id} · requested{" "}
              {timestamp(approval.requested_at)}
            </p>
            <p>{approval.reason}</p>
            <details>
              <summary>Context</summary>
              <pre className="json">{JSON.stringify(approval.context, null, 2)}</pre>
            </details>
            <div className="inline-form">
              <input
                value={notes[approval.approval_id] ?? ""}
                onChange={(event) =>
                  setNotes((current) => ({ ...current, [approval.approval_id]: event.target.value }))
                }
                placeholder="Reviewer note (optional)"
              />
              <button
                className="btn btn-approve"
                disabled={busy === approval.approval_id}
                onClick={() => void decide(approval, "approve")}
              >
                Approve
              </button>
              <button
                className="btn btn-reject"
                disabled={busy === approval.approval_id}
                onClick={() => void decide(approval, "reject")}
              >
                Reject
              </button>
            </div>
          </article>
        ))}
      </div>
    </Card>
  );
}
