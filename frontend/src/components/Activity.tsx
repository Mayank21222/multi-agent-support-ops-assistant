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
  money,
  relativeTime,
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

/** Keep whichever copy of a task changed most recently. */
function pickNewer(current: TaskRecord | undefined, next: TaskRecord): TaskRecord {
  if (!current) return next;
  const currentAt = atTime(current.updated_at);
  const nextAt = atTime(next.updated_at);
  if (currentAt === 0) return next;
  if (nextAt === 0) return current;
  return nextAt >= currentAt ? next : current;
}

function decisionTitle(approval: Approval): string {
  const verdict = approval.status === "approved" ? "Approved" : "Rejected";
  const action = approval.action_type.replace(/_/g, " ");
  return approval.amount_inr == null
    ? `${verdict} ${action}`
    : `${verdict} ${money(approval.amount_inr)} ${action}`;
}

export default function Activity({
  active = true,
  refreshSignal = 0,
  knownTasks = [],
  onOpenTask,
}: {
  /** Re-fetch when the tab becomes visible; the panel itself stays mounted. */
  active?: boolean;
  /** Global Refresh counter shared by every tab. */
  refreshSignal?: number;
  /** Requests this browser already knows about, so a partial read can't hide them. */
  knownTasks?: TaskView[];
  onOpenTask?: (task: TaskView) => void;
}) {
  const [tasks, setTasks] = useState<TaskRecord[]>([]);
  // Everything this tab has ever seen; the list only grows, so nothing the
  // reviewer just created can disappear between polls.
  const seenTasks = useRef(new Map<string, TaskRecord>());
  const knownRef = useRef<TaskView[]>(knownTasks);
  knownRef.current = knownTasks;
  const [approvals, setApprovals] = useState<Approval[]>([]);
  const [kind, setKind] = useState<Kind>("all");
  const [query, setQuery] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [opening, setOpening] = useState<string | null>(null);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const [taskList, approvalList] = await Promise.all([
        api<TaskRecord[]>("/tasks?limit=100"),
        api<Approval[]>("/approvals"),
      ]);
      const merged = seenTasks.current;
      for (const task of taskList) {
        merged.set(task.task_id, pickNewer(merged.get(task.task_id), task));
      }
      for (const task of knownRef.current) {
        merged.set(task.task_id, pickNewer(merged.get(task.task_id), task));
      }
      setTasks(
        [...merged.values()]
          .sort((a, b) => atTime(b.created_at) - atTime(a.created_at))
          .slice(0, 200),
      );
      setApprovals(approvalList);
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
              item.task.status,
              item.task.route,
              item.task.worker,
            ]
          : [
              item.approval.reason,
              item.approval.user_id,
              item.approval.action_type,
              item.approval.status,
              item.approval.decision_note,
            ];
      return parts.some((part) => (part ?? "").toString().toLowerCase().includes(needle));
    });
  }, [feed, kind, query]);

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
          ? "This task belonged to an earlier session that has since restarted. Its saved conversation is still in the New request tab; run with Docker or a persistent database for durable server history."
          : (err as Error).message,
      );
    } finally {
      setOpening(null);
    }
  }

  return (
    <Card
      title="Activity"
      subtitle="Every request and every approval decision in one timeline, newest first."
    >
      <div className="metrics activity-summary">
        <Metric label="Requests" value={totals.requests} />
        <Metric label="Completed" value={totals.completed} />
        <Metric label="Waiting on you" value={totals.waiting} />
        <Metric label="Decisions made" value={totals.decisions} />
      </div>

      <div className="toolbar">
        <input
          className="filter"
          value={query}
          onChange={(event) => setQuery(event.target.value)}
          placeholder="Filter by text, user or id"
          aria-label="Filter activity"
        />
        <Select value={kind} options={KIND_OPTIONS} onChange={setKind} ariaLabel="Filter activity" />
        <span className="muted small toolbar-note">
          {visible.length} of {feed.length} shown
        </span>
      </div>

      <ErrorBanner message={error} />

      {loading && feed.length === 0 && <ListSkeleton rows={4} />}
      {!loading && feed.length === 0 && (
        <Empty>
          Nothing has happened yet. Send a request from the <strong>New request</strong> tab and it
          will appear here with its outcome.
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
              title="Open this request and its execution log"
            >
              {item.kind === "request" ? (
                <StatusPill status={item.task.status} />
              ) : (
                <span className={`pill pill-${item.approval.status}`}>{item.approval.status}</span>
              )}
              <span className="activity-main">
                <span className="activity-title">
                  {item.kind === "request" ? item.task.request : decisionTitle(item.approval)}
                </span>
                <span className="muted small activity-meta">
                  {item.kind === "request"
                    ? [item.task.user_id, item.task.route?.replace(/_/g, " "), item.task.worker?.replace(/_/g, " ").replace(/worker/i, "agent")]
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
        Totals cover the last 100 requests and every approval recorded on this instance.
      </p>
    </Card>
  );
}
