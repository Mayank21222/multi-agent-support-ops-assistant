import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { ApiError, api } from "../api";
import type { Approval, TaskRecord, TaskView } from "../types";
import { IconChevron } from "../icons";
import {
  Card,
  Empty,
  ErrorBanner,
  ListSkeleton,
  Metric,
  Select,
  Spinner,
  StatusPill,
  approvalDeadline,
  money,
  relativeTime,
  statusLabel,
  timestamp,
} from "./ui";

type Kind = "all" | "requests" | "decisions";

type FeedItem =
  | { kind: "request"; id: string; at: string; task: TaskRecord }
  | { kind: "decision"; id: string; at: string; approval: Approval };

const KIND_OPTIONS: { value: Kind; label: string }[] = [
  { value: "all", label: "Everything" },
  { value: "requests", label: "Requests only" },
  { value: "decisions", label: "Decisions only" },
];

function atTime(value: string | null | undefined): number {
  if (!value) return 0;
  const parsed = new Date(value).getTime();
  return Number.isNaN(parsed) ? 0 : parsed;
}

function ownerLabel(task: TaskRecord): string {
  if (task.worker === "billing" || task.route === "billing_worker") return "Billing";
  if (task.worker === "technical" || task.route === "technical_worker") return "Technical";
  if (task.worker === "support") return "Support";
  if (task.route === "clarify") return "More detail";
  if (task.route === "respond") return "Direct answer";
  const fallback = task.worker || task.route || "Handled";
  const words = fallback.replace(/_(worker|agent)$/i, "").replace(/_/g, " ");
  return words.charAt(0).toUpperCase() + words.slice(1);
}

const ACTION_LABELS: Record<string, string> = {
  refund: "refund",
  billing_lookup: "billing check",
  troubleshoot: "help-article search",
};

function actionLabel(actionType: string): string {
  return ACTION_LABELS[actionType] ?? actionType.replace(/_/g, " ");
}

function decisionTitle(approval: Approval): string {
  const verdict = approval.status === "approved" ? "Approved" : "Rejected";
  const action = actionLabel(approval.action_type);
  return approval.amount_inr == null
    ? `${verdict} ${action}`
    : `${verdict} ${money(approval.amount_inr)} ${action}`;
}

export default function Activity({
  active = true,
  refreshSignal = 0,
  knownTasks = [],
  onOpenTask,
  onRestored,
  onReviewApprovals,
}: {
  /** Re-fetch when the tab becomes visible; the panel itself stays mounted. */
  active?: boolean;
  /** Global Refresh counter shared by every tab. */
  refreshSignal?: number;
  /** Requests this browser already knows about, so a partial read can't hide them. */
  knownTasks?: TaskView[];
  onOpenTask?: (task: TaskView) => void;
  /** Called after a restore so every panel can re-read the saved rows. */
  onRestored?: () => void;
  /** Opens the Approvals section from the deadline reminder. */
  onReviewApprovals?: () => void;
}) {
  const [tasks, setTasks] = useState<TaskRecord[]>([]);
  const knownRef = useRef<TaskView[]>(knownTasks);
  knownRef.current = knownTasks;
  const [approvals, setApprovals] = useState<Approval[]>([]);
  // Every pending decision for this customer, including ones made in an earlier
  // conversation, so the expiry reminder never under-reports.
  const [pendingAll, setPendingAll] = useState<Approval[]>([]);
  const [kind, setKind] = useState<Kind>("all");
  const [query, setQuery] = useState("");
  // Earlier requests stay hidden by default; a reviewer opts in explicitly
  // instead of the list silently growing with unrelated saved history.
  const [includeEarlier, setIncludeEarlier] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [opening, setOpening] = useState<string | null>(null);
  // A saved file is the honest way to keep records across a restart: the
  // serverless demo may forget them, but the reviewer's own copy does not.
  const [backupBusy, setBackupBusy] = useState<"save" | "restore" | null>(null);
  const [backupNote, setBackupNote] = useState<string | null>(null);
  // Nothing is written until the reviewer confirms what the file contains.
  const [pendingRestore, setPendingRestore] = useState<{
    file: File;
    snapshot: Record<string, unknown>;
    requests: number;
    decisions: number;
  } | null>(null);
  const restoreInput = useRef<HTMLInputElement | null>(null);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const known = knownRef.current;
      const knownIds = new Set(known.map((task) => task.task_id));
      const approvalList = await api<Approval[]>("/approvals");
      let taskList = known.map((task) => task as TaskRecord);
      let approvalFeed = approvalList.filter((approval) => knownIds.has(approval.task_id));

      if (includeEarlier) {
        // Saved requests from earlier conversations. A local copy always wins:
        // it is the full view, while the list endpoint returns task rows only.
        const saved = await api<TaskRecord[]>("/tasks?limit=200");
        const byId = new Map<string, TaskRecord>();
        for (const task of saved) byId.set(task.task_id, task);
        for (const task of known) byId.set(task.task_id, task as TaskRecord);
        taskList = [...byId.values()];
        approvalFeed = approvalList;
      }

      setTasks(
        taskList
          .sort((a, b) => atTime(b.created_at) - atTime(a.created_at))
          .slice(0, 200),
      );
      setApprovals(approvalFeed);
      setPendingAll(approvalList.filter((approval) => approval.status === "pending"));
      setError(null);
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setLoading(false);
    }
  }, [includeEarlier]);

  const seen = useRef<{ active: boolean; signal: number } | null>(null);
  useEffect(() => {
    const last = seen.current;
    const signalChanged = last !== null && last.signal !== refreshSignal;
    seen.current = { active, signal: refreshSignal };
    if (active || signalChanged) void load();
  }, [load, active, refreshSignal]);

  const totals = useMemo(() => {
    const decisions = approvals.filter((approval) => approval.status !== "pending");
    return {
      requests: tasks.length,
      completed: tasks.filter((task) => task.status === "completed").length,
      waiting: approvals.filter((approval) => approval.status === "pending").length,
      decisions: decisions.length,
      declined: tasks.filter(
        (task) => task.status === "out_of_scope" || task.status === "rejected",
      ).length,
    };
  }, [tasks, approvals]);

  // A decision that runs out while the reviewer is on Activity is easy to miss.
  // Surface only the ones that are close to expiring, soonest first.
  const expiringSoon = useMemo(() => {
    return pendingAll
      .map((approval) => ({ approval, deadline: approvalDeadline(approval.expires_at) }))
      .filter((item) => item.deadline !== null && item.deadline.urgent)
      .sort((a, b) => atTime(a.approval.expires_at) - atTime(b.approval.expires_at));
  }, [pendingAll]);

  const feed = useMemo<FeedItem[]>(() => {
    const items: FeedItem[] = [
      ...tasks.map((task) => ({
        kind: "request" as const,
        id: task.task_id,
        at: task.created_at,
        task,
      })),
      ...approvals
        .filter((approval) => approval.decided_at)
        .map((approval) => ({
          kind: "decision" as const,
          id: approval.approval_id,
          at: approval.decided_at as string,
          approval,
        })),
    ];
    return items.sort((a, b) => atTime(b.at) - atTime(a.at));
  }, [tasks, approvals]);

  const visible = useMemo(() => {
    const needle = query.trim().toLowerCase();
    return feed.filter((item) => {
      if (kind === "requests" && item.kind !== "request") return false;
      if (kind === "decisions" && item.kind !== "decision") return false;
      if (!needle) return true;
      const parts =
        item.kind === "request"
          ? [
              item.task.request,
              item.task.user_id,
              item.task.task_id,
              statusLabel(item.task.status),
              ownerLabel(item.task),
            ]
          : [
              item.approval.reason,
              item.approval.user_id,
              item.approval.approval_id,
              item.approval.action_type,
              statusLabel(item.approval.status),
              item.approval.decision_note,
            ];
      return parts.some((part) => (part ?? "").toString().toLowerCase().includes(needle));
    });
  }, [feed, kind, query]);

  async function saveCopy() {
    setBackupBusy("save");
    setBackupNote(null);
    try {
      const snapshot = await api<Record<string, unknown>>("/admin/export");
      const blob = new Blob([JSON.stringify(snapshot, null, 2)], {
        type: "application/json",
      });
      const url = URL.createObjectURL(blob);
      const link = document.createElement("a");
      link.href = url;
      link.download = `support-records-${new Date().toISOString().slice(0, 10)}.json`;
      document.body.appendChild(link);
      link.click();
      link.remove();
      URL.revokeObjectURL(url);
      setBackupNote("Saved. Keep the file to load these records again after the demo restarts.");
    } catch (err) {
      setBackupNote((err as Error).message);
    } finally {
      setBackupBusy(null);
    }
  }

  /** Read the file and describe it; the reviewer still has to confirm. */
  async function reviewCopy(file: File) {
    setBackupNote(null);
    setPendingRestore(null);
    let snapshot: Record<string, unknown>;
    try {
      const parsed = JSON.parse(await file.text()) as Record<string, unknown>;
      if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) throw new Error("shape");
      snapshot = parsed;
    } catch {
      setBackupNote("That file is not a saved copy. Choose the file you downloaded here.");
      if (restoreInput.current) restoreInput.current.value = "";
      return;
    }
    const requests = Array.isArray(snapshot.tasks) ? snapshot.tasks.length : 0;
    const decisions = Array.isArray(snapshot.approvals) ? snapshot.approvals.length : 0;
    if (requests === 0 && decisions === 0) {
      setBackupNote("That file does not contain saved requests or decisions.");
      if (restoreInput.current) restoreInput.current.value = "";
      return;
    }
    setPendingRestore({ file, snapshot, requests, decisions });
  }

  async function restoreCopy() {
    if (!pendingRestore) return;
    setBackupBusy("restore");
    setBackupNote(null);
    try {
      const result = await api<{ restored?: number | Record<string, number> }>(
        "/admin/restore",
        {
          method: "POST",
          body: JSON.stringify({ snapshot: pendingRestore.snapshot }),
        },
      );
      // The API reports a per-table breakdown; the console shows one number.
      const total =
        typeof result.restored === "number"
          ? result.restored
          : Object.values(result.restored ?? {}).reduce(
              (sum, count) => sum + (Number(count) || 0),
              0,
            );
      const requests = pendingRestore.requests;
      const decisions = pendingRestore.decisions;
      setBackupNote(
        total === 0
          ? "Those records are already saved here, so nothing needed adding."
          : `Restored ${requests} ${requests === 1 ? "request" : "requests"} and ${decisions} ${decisions === 1 ? "decision" : "decisions"}.`,
      );
      setPendingRestore(null);
      // Restored rows are "earlier" records, so show them instead of leaving
      // the reviewer staring at an unchanged list.
      setIncludeEarlier(true);
      onRestored?.();
    } catch (err) {
      setBackupNote((err as Error).message);
    } finally {
      setBackupBusy(null);
      if (restoreInput.current) restoreInput.current.value = "";
    }
  }

  async function open(item: FeedItem) {
    if (!onOpenTask) return;
    const taskId = item.kind === "request" ? item.task.task_id : item.approval.task_id;
    // The conversation in this browser already holds the full task. Prefer it,
    // because a serverless cold start legitimately no longer has the row.
    const local = knownRef.current.find((task) => task.task_id === taskId);
    if (local) {
      setError(null);
      onOpenTask(local);
      return;
    }
    setOpening(item.id);
    setError(null);
    try {
      onOpenTask(await api<TaskView>(`/tasks/${taskId}`));
    } catch (err) {
      setError(
        err instanceof ApiError && err.status === 404
          ? "That request is no longer saved by the demo. Send it again from the New request tab to see it here."
          : (err as Error).message,
      );
    } finally {
      setOpening(null);
    }
  }

  return (
    <Card
      title={includeEarlier ? "Activity" : "This conversation"}
      subtitle={
        includeEarlier
          ? "Requests and approval decisions saved by this demo, newest first."
          : "Requests and approval decisions in this conversation, newest first."
      }
    >
      <div className="metrics activity-summary">
        <Metric label="Requests" value={totals.requests} />
        <Metric label="Completed" value={totals.completed} />
        <Metric label="Waiting on you" value={totals.waiting} />
        <Metric label="Decisions made" value={totals.decisions} />
      </div>

      {expiringSoon.length > 0 && (
        <div
          className={`banner ${expiringSoon.some((item) => item.deadline?.expired) ? "banner-error" : "banner-warn"} activity-deadline`}
          role="status"
        >
          <div className="activity-deadline-text">
            <strong>
              {expiringSoon.length === 1
                ? "A refund decision is close to its deadline"
                : `${expiringSoon.length} refund decisions are close to their deadlines`}
            </strong>
            <ul className="activity-deadline-list">
              {expiringSoon.map(({ approval, deadline }) => (
                <li key={approval.approval_id}>
                  {money(approval.amount_inr)} for {approval.user_id} — {deadline?.label}
                </li>
              ))}
            </ul>
            {expiringSoon.some((item) => item.deadline?.expired) && (
              <span className="muted small">
                Nothing was sent for a decision that ran out, so no refund happened.
              </span>
            )}
          </div>
          {onReviewApprovals && (
            <button type="button" className="btn" onClick={onReviewApprovals}>
              Open Approvals
            </button>
          )}
        </div>
      )}

      <div className="toolbar">
        <input
          className="filter"
          value={query}
          onChange={(event) => setQuery(event.target.value)}
          placeholder="Search activity"
          aria-label="Filter activity"
        />
        <Select value={kind} options={KIND_OPTIONS} onChange={setKind} ariaLabel="Filter activity" />
        <button
          type="button"
          className="btn toolbar-toggle"
          aria-pressed={includeEarlier}
          onClick={() => setIncludeEarlier((current) => !current)}
          title="Include requests saved earlier by the demo, not only this conversation"
        >
          {includeEarlier ? "Showing earlier requests" : "Show earlier requests"}
        </button>
        <span className="muted small toolbar-note">
          {visible.length} of {feed.length} shown
        </span>
      </div>

      {includeEarlier && (
        <p className="muted small activity-note">
          Earlier requests saved by this demo are included. The hosted demo can clear its
          records when it restarts, so older rows may be unavailable.
        </p>
      )}

      <ErrorBanner message={error} />

      {loading && feed.length === 0 && <ListSkeleton rows={4} />}
      {!loading && feed.length === 0 && (
        <Empty>
          {includeEarlier ? (
            <>
              No saved requests were found. Send one from the <strong>New request</strong> tab
              and it will appear here.
            </>
          ) : (
            <>
              Nothing has happened in this conversation yet. Send a request from the{" "}
              <strong>New request</strong> tab and it will appear here with its outcome.
            </>
          )}
          <span className="activity-empty-restore">
            <span className="muted small">Saved a copy earlier?</span>
            <button
              type="button"
              className="btn"
              onClick={() => restoreInput.current?.click()}
            >
              Restore a copy
            </button>
          </span>
        </Empty>
      )}
      {feed.length > 0 && visible.length === 0 && (
        <Empty>Nothing matches this filter.</Empty>
      )}

      <ul className="activity-list">
        {visible.map((item) => (
          <li key={`${item.kind}-${item.id}`}>
            <button
              className="activity-item"
              onClick={() => void open(item)}
              disabled={opening !== null}
              title="Open this request"
            >
              {item.kind === "request" ? (
                <StatusPill status={item.task.status} />
              ) : (
                <span className={`pill pill-${item.approval.status}`}>
                  {statusLabel(item.approval.status)}
                </span>
              )}
              <span className="activity-main">
                <span className="activity-title">
                  {item.kind === "request" ? item.task.request : decisionTitle(item.approval)}
                </span>
                <span className="muted small activity-meta">
                  {item.kind === "request"
                    ? [item.task.user_id, ownerLabel(item.task)]
                        .filter(Boolean)
                        .join(" · ")
                    : [
                        item.approval.user_id,
                        item.approval.decided_by
                          ? `decided by ${item.approval.decided_by}`
                          : "decided",
                        item.approval.decision_note,
                      ]
                        .filter(Boolean)
                        .join(" · ")}
                </span>
              </span>
              {opening === item.id ? (
                <Spinner />
              ) : (
                <time
                  className="activity-time muted small"
                  dateTime={item.at}
                  title={timestamp(item.at)}
                >
                  {relativeTime(item.at)}
                </time>
              )}
              <span className="chevron" aria-hidden>
                <IconChevron size={15} />
              </span>
            </button>
          </li>
        ))}
      </ul>

      <p className="muted small activity-foot">
        {includeEarlier
          ? "Totals cover this conversation and the earlier saved requests you chose to show."
          : "Totals cover the requests and approvals in this conversation."}
      </p>

      <div className="activity-backup">
        <div>
          <strong>Keep these records</strong>
          <p className="muted small">
            Save a file to your computer, then load it again if the hosted demo forgets its
            records. Only the fictional demo records are included.
          </p>
        </div>
        <div className="inline-form">
          <button
            type="button"
            className="btn"
            onClick={() => void saveCopy()}
            disabled={backupBusy !== null}
            title="Download a file with the saved requests and decisions"
          >
            {backupBusy === "save" ? <Spinner /> : null}
            Save a copy
          </button>
          <button
            type="button"
            className="btn"
            onClick={() => restoreInput.current?.click()}
            disabled={backupBusy !== null}
            title="Load a file you saved earlier"
          >
            {backupBusy === "restore" ? <Spinner /> : null}
            Restore a copy
          </button>
          {/* The visible button opens this picker, so it must not become a
              second, invisible stop in the Tab order. */}
          <input
            ref={restoreInput}
            type="file"
            accept="application/json,.json"
            className="sr-only"
            tabIndex={-1}
            aria-label="Choose a saved copy of the records to restore"
            onChange={(event) => {
              const file = event.target.files?.[0];
              if (file) void reviewCopy(file);
            }}
          />
        </div>
        {pendingRestore && (
          <div className="activity-restore" role="group" aria-label="Confirm restoring a saved copy">
            <p className="small">
              <strong>{pendingRestore.file.name}</strong> contains {pendingRestore.requests}{" "}
              {pendingRestore.requests === 1 ? "request" : "requests"} and{" "}
              {pendingRestore.decisions} {pendingRestore.decisions === 1 ? "decision" : "decisions"}.
              Loading it adds them next to anything already saved here.
            </p>
            <div className="inline-form">
              <button
                type="button"
                className="btn btn-primary"
                onClick={() => void restoreCopy()}
                disabled={backupBusy !== null}
              >
                {backupBusy === "restore" ? <Spinner /> : null}
                Restore these records
              </button>
              <button
                type="button"
                className="btn btn-ghost"
                onClick={() => {
                  setPendingRestore(null);
                  setBackupNote(null);
                  if (restoreInput.current) restoreInput.current.value = "";
                }}
              >
                Cancel
              </button>
            </div>
          </div>
        )}
        {backupNote && (
          <p className="muted small">
            <span role="status">{backupNote}</span>
          </p>
        )}
      </div>
    </Card>
  );
}
