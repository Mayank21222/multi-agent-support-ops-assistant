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
        <span className="brand-mark" aria-hidden>
          🛟
        </span>
        <div>
          <strong>Support Ops</strong>
          <small>LangGraph console</small>
        </div>
      </div>

      {loading && !health && <p className="muted">Checking API…</p>}

      {health && (
        <>
          <div className={`status status-${health.status === "ok" ? "ok" : "bad"}`}>
            <span className="dot" aria-hidden />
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
              <dt>Storage</dt>
              <dd>
                {health.serverless ? (
                  <span className="pill pill-waiting-for-approval" title="Serverless instance storage">
                    ephemeral
                  </span>
                ) : (
                  "persistent"
                )}
              </dd>
            </div>
            <div>
              <dt>API</dt>
              <dd>
                <code className="break">{API_BASE}</code>
              </dd>
            </div>
          </dl>
          <a className="sidebar-link" href={`${API_BASE}/docs`} target="_blank" rel="noreferrer">
            Open API docs ↗
          </a>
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
        Demo data is synthetic.{" "}
        {health?.serverless
          ? "This deployment is serverless: its database lives in one function instance, so a cold start clears tasks, approvals and memory."
          : "Storage is local to the running service; restarting it clears tasks, approvals and memory."}
      </p>
    </aside>
  );
}
