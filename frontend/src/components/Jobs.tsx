import { useCallback, useEffect, useRef, useState } from "react";
import { api } from "../api";
import type { Job } from "../types";
import { useToast } from "../hooks/useToast";
import {
  Card,
  Empty,
  ErrorBanner,
  Select,
  Spinner,
  StatusPill,
  TableSkeleton,
  relativeTime,
  timestamp,
} from "./ui";

const DEMO_JOBS: { idempotency_key: string; job_type: string }[] = [
  { idempotency_key: "console:success", job_type: "demo_success" },
  { idempotency_key: "console:flaky", job_type: "demo_flaky" },
  { idempotency_key: "console:dead", job_type: "demo_permanent_failure" },
];

const STATUSES = ["all", "pending", "running", "succeeded", "failed", "dead_letter"] as const;

const STATUS_OPTIONS = STATUSES.map((value) => ({
  value,
  label:
    value === "all"
      ? "All statuses"
      : value.charAt(0).toUpperCase() + value.slice(1).replace(/_/g, " "),
}));

export default function Jobs({ active = true, refreshSignal = 0 }: {
  active?: boolean;
  /** Global Refresh counter shared by every tab. */
  refreshSignal?: number;
}) {
  const [jobs, setJobs] = useState<Job[]>([]);
  const [status, setStatus] = useState<(typeof STATUSES)[number]>("all");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState<"enqueue" | "run" | null>(null);
  const [loading, setLoading] = useState(false);
  const toast = useToast();

  const load = useCallback(async () => {
    setLoading(true);
    try {
      setJobs(await api<Job[]>("/jobs?include_history=true&limit=50"));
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

  async function enqueue() {
    setBusy("enqueue");
    setError(null);
    try {
      let created = 0;
      for (const job of DEMO_JOBS) {
        const result = await api<{ created: boolean }>("/jobs", {
          method: "POST",
          body: JSON.stringify({ ...job, payload: {} }),
        });
        if (result.created) created += 1;
      }
      const message =
        created === DEMO_JOBS.length
          ? `Enqueued ${created} demo jobs.`
          : `Added ${created} new job${created === 1 ? "" : "s"}; ${DEMO_JOBS.length - created} already existed (idempotency keys are fixed).`;
      toast.push(message, created > 0 ? "success" : "info");
      await load();
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setBusy(null);
    }
  }

  async function runDue() {
    setBusy("run");
    setError(null);
    try {
      const result = await api<{ processed: number }>("/jobs/run-due", { method: "POST" });
      toast.push(
        result.processed === 0
          ? "No jobs are due yet — retries use exponential backoff."
          : `Processed ${result.processed} due job run${result.processed === 1 ? "" : "s"}.`,
        "success",
      );
      await load();
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setBusy(null);
    }
  }

  const visible = status === "all" ? jobs : jobs.filter((job) => job.status === status);
  const pending = jobs.filter((job) => job.status === "pending" || job.status === "running").length;

  return (
    <Card
      title="Durable job queue"
      subtitle="Idempotency keys, exponential retries, attempt history and dead-lettering. The demo handlers fail on purpose."
      actions={
        <>
          <span className="muted small">{pending} active</span>
          <button className="btn" onClick={() => void enqueue()} disabled={busy !== null}>
            {busy === "enqueue" ? <Spinner /> : "Enqueue demo jobs"}
          </button>
          <button className="btn btn-primary" onClick={() => void runDue()} disabled={busy !== null}>
            {busy === "run" ? <Spinner /> : "Run due jobs"}
          </button>
        </>
      }
    >
      <ErrorBanner message={error} />

      {jobs.length > 0 && (
        <div className="row">
          <Select
            value={status}
            options={STATUS_OPTIONS}
            onChange={setStatus}
            ariaLabel="Filter jobs by status"
          />
          <span className="muted small">
            {visible.length} of {jobs.length} jobs
          </span>
        </div>
      )}

      {loading && jobs.length === 0 ? (
        <TableSkeleton rows={3} columns={5} />
      ) : jobs.length === 0 && !loading ? (
        <Empty>
          No jobs yet. “Enqueue demo jobs” adds one that succeeds, one that retries, and one that
          dead-letters.
        </Empty>
      ) : visible.length === 0 ? (
        <Empty>No job with this status.</Empty>
      ) : (
        <>
          <div className="table-wrap">
            <table className="table">
              <thead>
                <tr>
                  <th>Job</th>
                  <th>Status</th>
                  <th>Attempts</th>
                  <th>Next run</th>
                  <th>Last error</th>
                </tr>
              </thead>
              <tbody>
                {visible.map((job) => (
                  <tr key={job.job_id}>
                    <td>
                      <code>{job.job_type}</code>
                    </td>
                    <td>
                      <StatusPill status={job.status} />
                    </td>
                    <td>
                      {job.attempts} / {job.max_attempts}
                    </td>
                    <td title={timestamp(job.next_run_at)}>{relativeTime(job.next_run_at)}</td>
                    <td className="muted small">{job.last_error ?? "—"}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>

          {visible
            .filter((job) => job.attempts_history.length > 0)
            .map((job) => (
              <details key={job.job_id}>
                <summary>
                  Attempts · <code>{job.job_id}</code>
                </summary>
                <pre className="json">{JSON.stringify(job.attempts_history, null, 2)}</pre>
              </details>
            ))}
        </>
      )}
    </Card>
  );
}
