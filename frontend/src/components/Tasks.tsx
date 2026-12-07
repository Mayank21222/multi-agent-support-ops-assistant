import { useCallback, useEffect, useMemo, useState } from "react";
import { api } from "../api";
import type { TaskRecord, TaskView } from "../types";
import TaskCard from "./TaskCard";
import { IconChevron } from "../icons";
import {
  Card,
  Empty,
  ErrorBanner,
  ListSkeleton,
  Spinner,
  StatusPill,
  relativeTime,
  timestamp,
} from "./ui";

const STATUSES = [
  "all",
  "completed",
  "waiting_for_approval",
  "waiting_for_clarification",
  "out_of_scope",
  "rejected",
  "failed",
] as const;

export default function Tasks({ onOpenTask }: { onOpenTask?: (task: TaskView) => void }) {
  const [limit, setLimit] = useState(25);
  const [status, setStatus] = useState<(typeof STATUSES)[number]>("all");
  const [query, setQuery] = useState("");
  const [tasks, setTasks] = useState<TaskRecord[]>([]);
  const [openId, setOpenId] = useState<string | null>(null);
  const [detail, setDetail] = useState<TaskView | null>(null);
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

  useEffect(() => {
    void load(limit);
  }, [load, limit]);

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
      return;
    }
    setOpenId(task.task_id);
    setDetail(null);
    try {
      setDetail(await api<TaskView>(`/tasks/${task.task_id}`));
    } catch (err) {
      setError((err as Error).message);
    }
  }

  return (
    <Card
      title="Recent tasks"
      subtitle="Every routing decision, tool call and approval is persisted with the task."
      actions={
        <button className="btn" onClick={() => void load(limit)} disabled={loading}>
          {loading ? <Spinner /> : "Refresh"}
        </button>
      }
    >
      <div className="toolbar">
        <input
          className="filter"
          value={query}
          onChange={(event) => setQuery(event.target.value)}
          placeholder="Filter by text, id or user"
          aria-label="Filter tasks"
        />
        <select value={status} onChange={(event) => setStatus(event.target.value as typeof status)} aria-label="Filter by status">
          {STATUSES.map((value) => (
            <option key={value} value={value}>
              {value === "all" ? "all statuses" : value.replace(/_/g, " ")}
            </option>
          ))}
        </select>
        <select value={limit} onChange={(event) => setLimit(Number(event.target.value))} aria-label="Rows">
          {[10, 25, 50, 100].map((value) => (
            <option key={value} value={value}>
              {value} rows
            </option>
          ))}
        </select>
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
                        void load(limit);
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
