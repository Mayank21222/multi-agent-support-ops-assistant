import { useCallback, useEffect, useState } from "react";
import { api } from "../api";
import type { TaskRecord, TaskView } from "../types";
import TaskCard from "./TaskCard";
import { Card, Empty, ErrorBanner, StatusPill, timestamp } from "./ui";

export default function Tasks() {
  const [limit, setLimit] = useState(25);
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
        <>
          <select value={limit} onChange={(event) => setLimit(Number(event.target.value))}>
            {[10, 25, 50, 100].map((value) => (
              <option key={value} value={value}>
                {value} rows
              </option>
            ))}
          </select>
          <button className="btn" onClick={() => void load(limit)} disabled={loading}>
            {loading ? "Loading…" : "Refresh"}
          </button>
        </>
      }
    >
      <ErrorBanner message={error} />
      {tasks.length === 0 && !loading && <Empty>No tasks yet. Send a request from the first tab.</Empty>}

      <ul className="task-list">
        {tasks.map((task) => (
          <li key={task.task_id}>
            <button className="task-row" onClick={() => void open(task)}>
              <StatusPill status={task.status} />
              <span className="task-request">{task.request}</span>
              <span className="muted small">
                {task.user_id} · {task.provider} · {timestamp(task.created_at)}
              </span>
              <span className="chevron">{openId === task.task_id ? "▾" : "▸"}</span>
            </button>
            {openId === task.task_id && (
              <div className="task-detail">
                {detail ? (
                  <TaskCard
                    task={detail}
                    onUpdate={(updated) => {
                      setDetail(updated);
                      void load(limit);
                    }}
                  />
                ) : (
                  <p className="muted">Loading details…</p>
                )}
              </div>
            )}
          </li>
        ))}
      </ul>
    </Card>
  );
}
