import { useCallback, useEffect, useState } from "react";
import { api } from "../api";
import type { Job } from "../types";
import { Card, Empty, ErrorBanner, Notice, StatusPill, timestamp } from "./ui";

const DEMO_JOBS: { idempotency_key: string; job_type: string }[] = [
  { idempotency_key: "console:success", job_type: "demo_success" },
  { idempotency_key: "console:flaky", job_type: "demo_flaky" },
  { idempotency_key: "console:dead", job_type: "demo_permanent_failure" },
];

export default function Jobs() {
  const [jobs, setJobs] = useState<Job[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [flash, setFlash] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const load = useCallback(async () => {
    try {
      setJobs(await api<Job[]>("/jobs?include_history=true&limit=50"));
      setError(null);
    } catch (err) {
      setError((err as Error).message);
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  async function enqueue() {
    setBusy(true);
    setError(null);
    setFlash(null);
    try {
      for (const job of DEMO_JOBS) {
        await api("/jobs", {
          method: "POST",
          body: JSON.stringify({ ...job, payload: {} }),
        });
      }
      setFlash("Enqueued three demo jobs (duplicate keys return the existing job).");
      await load();
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setBusy(false);
    }
  }

  async function runDue() {
    setBusy(true);
    setError(null);
    setFlash(null);
    try {
      const result = await api<{ processed: number }>("/jobs/run-due", { method: "POST" });
      setFlash(`Processed ${result.processed} due job runs.`);
      await load();
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setBusy(false);
    }
  }

  return (
    <Card
      title="Durable job queue"
      subtitle="Idempotency keys, exponential retries, attempt history and dead-lettering. The demo handlers fail on purpose."
      actions={
        <>
          <button className="btn" onClick={() => void enqueue()} disabled={busy}>
            Enqueue demo jobs
          </button>
          <button className="btn" onClick={() => void runDue()} disabled={busy}>
            Run due jobs
          </button>
          <button className="btn" onClick={() => void load()}>
            Refresh
          </button>
        </>
      }
    >
      <ErrorBanner message={error} />
      {flash && <Notice tone="success">{flash}</Notice>}

      {jobs.length === 0 ? (
        <Empty>No jobs yet.</Empty>
      ) : (
        <>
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
              {jobs.map((job) => (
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
                  <td>{timestamp(job.next_run_at)}</td>
                  <td className="muted small">{job.last_error ?? "—"}</td>
                </tr>
              ))}
            </tbody>
          </table>

          {jobs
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
