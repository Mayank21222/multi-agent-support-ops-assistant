import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { api } from "../api";
import type { TaskRecord, TaskView } from "../types";
import TaskCard from "./TaskCard";
import { IconChevron } from "../icons";
import {
  Card,
  Empty,
  ErrorBanner,
  ListSkeleton,
  Select,
  Spinner,
  StatusPill,
  relativeTime,
  timestamp,
} from "./ui";

const STATUSES = [
  "all",
      "completed",
    "running",
    "waiting_for_approval",
    "waiting_for_clarification",
    "out_of_scope",
    "max_steps_exceeded",
  "rejected",
  "failed",
] as const;

const STATUS_OPTIONS = STATUSES.map((value) => ({
  value,
  label:
    value === "all"
      ? "All statuses"
      : value.charAt(0).toUpperCase() + value.slice(1).replace(/_/g, " "),
}));

const LIMIT_OPTIONS = [10, 25, 50, 100].map((value) => ({ value, label: `${value} rows` }));

export default function Tasks({ onOpenTask, onChanged, active = true, refreshSignal = 0 }: {
  onOpenTask?: (task: TaskView) => void;
  /** Tell the console a decision changed state so it can sync other tabs. */
  onChanged?: () => void;
  /** Re-fetch when the tab becomes visible; the panel itself stays mounted. */
  active?: boolean;
  /** Global Refresh counter shared by every tab. */
  refreshSignal?: number;
}) {
  const [limit, setLimit] = useState(25);
  const [status, setStatus] = useState<(typeof STATUSES)[number]>("all");
  const [query, setQuery] = useState("");
  const [tasks, setTasks] = useState<TaskRecord[]>([]);
  const [openId, setOpenId] = useState<string | null>(null);
  const [detail, setDetail] = useState<TaskView | null>(null);
  const [detailError, setDetailError] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);

  const load = useCallback(async (count: number) => {
    setLoading(true);
    try {
      setTasks(await api<TaskRecord[]>(`/tasks?limit=${count}`));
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
    if (active || signalChanged) void load(limit);
  }, [load, limit, active, refreshSignal]);

  const visible = useMemo(() => {
    const needle = query.trim().toLowerCase();
    return tasks.filter((task) => {
      if (status !== "all" && task.status !== status) return false;
      if (!needle) return true;
      return (
        task.request.toLowerCase().includes(needle) ||
        task.task_id.toLowerCase().includes(needle) ||
        task.user_id.toLowerCase().includes(needle)
      );
    });
  }, [tasks, status, query]);

  async function open(task: TaskRecord) {
    if (openId === task.task_id) {
      setOpenId(null);
      setDetail(null);
      setDetailError(null);
      return;
    }
    setOpenId(task.task_id);
    setDetail(null);
    setDetailError(null);
    try {
      setDetail(await api<TaskView>(`/tasks/${task.task_id}`));
    } catch (err) {
      setDetailError((err as Error).message);
    }
  }

  return (
    <Card
      title="Recent tasks"
      subtitle="Every routing decision, tool call and approval is persisted with the task."
    >
      <div className="toolbar">
        <input
          className="filter"
          value={query}
          onChange={(event) => setQuery(event.target.value)}
          placeholder="Filter by text, id or user"
          aria-label="Filter tasks"
        />
        <Select
          value={status}
          options={STATUS_OPTIONS}
          onChange={setStatus}
          ariaLabel="Filter by status"
        />
        <Select
          value={limit}
          options={LIMIT_OPTIONS}
          onChange={setLimit}
          ariaLabel="Rows per page"
        />
        <span className="muted small toolbar-note">
          {visible.length} of {tasks.length} shown
        </span>
      </div>

      <ErrorBanner message={error} />
      {loading && tasks.length === 0 && <ListSkeleton rows={4} />}
      {tasks.length === 0 && !loading && (
        <Empty>No tasks yet. Send a request from the first tab.</Empty>
      )}
      {tasks.length > 0 && visible.length === 0 && (
        <Empty>No task matches this filter.</Empty>
      )}

      <ul className="task-list">
        {visible.map((task) => (
          <li key={task.task_id}>
            <button
              className={`task-row ${openId === task.task_id ? "task-row-open" : ""}`}
              onClick={() => void open(task)}
              aria-expanded={openId === task.task_id}
            >
              <StatusPill status={task.status} />
              <span className="task-request" title={task.request}>
                {task.request}
              </span>
              <span className="muted small task-meta">
                {task.user_id} · {task.provider} ·{" "}
                <time dateTime={task.created_at} title={timestamp(task.created_at)}>
                  {relativeTime(task.created_at)}
                </time>
              </span>
              <span className={`chevron ${openId === task.task_id ? "chevron-open" : ""}`} aria-hidden>
                <IconChevron size={15} />
              </span>
            </button>
            {openId === task.task_id && (
              <div className="task-detail">
                {detail ? (
                  <>
                    <TaskCard
                      task={detail}
                      onUpdate={(updated) => {
                        setDetail(updated);
                        if (onChanged) onChanged();
                        else void load(limit);
                      }}
                    />
                    {onOpenTask && (
                      <div className="form-actions">
                        <button className="btn btn-quiet" onClick={() => onOpenTask(detail)}>
                          Open in request tab
                        </button>
                      </div>
                    )}
                  </>
                ) : detailError ? (
                  <div className="form-actions">
                    <ErrorBanner message={detailError} />
                    <button
                      className="btn"
                      onClick={() => {
                        const current = tasks.find((item) => item.task_id === openId);
                        if (current) void open(current);
                      }}
                    >
                      Retry
                    </button>
                  </div>
                ) : (
                  <p className="muted">
                    <Spinner label="Loading details…" />
                  </p>
                )}
              </div>
            )}
          </li>
        ))}
      </ul>
    </Card>
  );
}
