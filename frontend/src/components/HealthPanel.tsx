import type { Health } from "../types";
import { API_BASE } from "../api";

export default function HealthPanel({ health, error, loading }: {
  health: Health | null;
  error: string | null;
  loading: boolean;
}) {
  return (
    <aside className="sidebar">
      <div className="brand">
        <span className="brand-mark">🛟</span>
        <div>
          <strong>Support Ops</strong>
          <small>LangGraph console</small>
        </div>
      </div>

      {loading && !health && <p className="muted">Checking API…</p>}

      {health && (
        <>
          <div className={`status status-${health.status === "ok" ? "ok" : "bad"}`}>
            <span className="dot" />
            API {health.status}
          </div>
          <dl className="facts">
            <div>
              <dt>Provider</dt>
              <dd>
                <code>{health.provider}</code>
                {!health.provider_healthy && <span className="pill pill-failed">unhealthy</span>}
              </dd>
            </div>
            <div>
              <dt>Database</dt>
              <dd>{health.database ? "connected" : "unavailable"}</dd>
            </div>
            <div>
              <dt>Checkpoints</dt>
              <dd>{health.checkpointer}</dd>
            </div>
            <div>
              <dt>Queue</dt>
              <dd>
                {health.queue_backend} · {health.queue_pending} pending
              </dd>
            </div>
            <div>
              <dt>API</dt>
              <dd>
                <code className="break">{API_BASE}</code>
              </dd>
            </div>
          </dl>
        </>
      )}

      {error && (
        <p className="sidebar-error">
          <strong>API unavailable</strong>
          <br />
          {error}
        </p>
      )}

      <p className="fineprint">
        Demo data is synthetic. Storage is local to the running service; a restart
        or new serverless instance resets tasks, approvals and memory.
      </p>
    </aside>
  );
}
