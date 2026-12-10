import type { ComponentType, KeyboardEvent } from "react";
import type { Health } from "../types";
import { IconActivity, IconBook, IconChat, IconShield } from "../icons";
import type { Tab } from "../App";

/** "gemini:gemini-2.5-flash" is a provider plus a model, not one long name. */
function providerParts(name: string): { label: string; model?: string }[] {
  return name.split("+").map((part) => {
    const [base, ...rest] = part.split(":");
    const key = base.trim();
    const label =
      key === "rulebased"
        ? "Built-in rules"
        : key === "rulebased-fallback"
          ? "Built-in backup"
          : key === "gemini"
            ? "Gemini"
            : key === "ollama"
              ? "Local AI"
              : key.charAt(0).toUpperCase() + key.slice(1);
    return { label, model: rest.join(":") || undefined };
  });
}

const NAV: { id: Tab; label: string; icon: ComponentType<{ size?: number }> }[] = [
  { id: "guide", label: "Guide", icon: IconBook },
  { id: "request", label: "New request", icon: IconChat },
  { id: "approvals", label: "Approvals", icon: IconShield },
  { id: "activity", label: "Activity", icon: IconActivity },
];

export default function Sidebar({ health, error, tab, onSelect, approvalCount }: {
  health: Health | null;
  error: string | null;
  tab: Tab;
  onSelect: (tab: Tab) => void;
  approvalCount: number | null;
}) {
  function onKeyDown(event: KeyboardEvent<HTMLButtonElement>, index: number) {
    const keys = ["ArrowDown", "ArrowUp", "Home", "End"];
    if (!keys.includes(event.key)) return;
    event.preventDefault();
    const next =
      event.key === "Home"
        ? 0
        : event.key === "End"
          ? NAV.length - 1
          : event.key === "ArrowDown"
            ? (index + 1) % NAV.length
            : (index - 1 + NAV.length) % NAV.length;
    onSelect(NAV[next].id);
    document.getElementById(`nav-${NAV[next].id}`)?.focus();
  }

  return (
    <aside className="sidebar">
      <div className="brand">
        <span className="brand-mark" aria-hidden>
          <svg viewBox="0 0 32 32" width="30" height="30">
            <defs>
              <linearGradient id="brandGrad" x1="0" y1="0" x2="1" y2="1">
                <stop offset="0%" stopColor="#6d8bff" />
                <stop offset="100%" stopColor="#3b5bdb" />
              </linearGradient>
            </defs>
            <rect width="32" height="32" rx="9" fill="url(#brandGrad)" />
            <circle cx="16" cy="16" r="8" fill="none" stroke="#fff" strokeWidth="2.6" />
            <path
              d="M16 8v3.6M16 20.4V24M8 16h3.6M20.4 16H24"
              stroke="#fff"
              strokeWidth="2.6"
              strokeLinecap="round"
            />
          </svg>
        </span>
        <div className="brand-text">
          <strong>Support Ops</strong>
          <small>Support assistant</small>
        </div>
      </div>

      <nav className="nav" role="tablist" aria-label="Console sections" aria-orientation="vertical">
        {NAV.map((item, index) => {
          const Icon = item.icon;
          const active = tab === item.id;
          return (
            <button
              key={item.id}
              id={`nav-${item.id}`}
              role="tab"
              aria-selected={active}
              aria-controls={`panel-${item.id}`}
              tabIndex={active ? 0 : -1}
              className={`nav-item ${active ? "nav-item-active" : ""}`}
              onClick={() => onSelect(item.id)}
              onKeyDown={(event) => onKeyDown(event, index)}
            >
              <Icon size={17} />
              <span>{item.label}</span>
              {item.id === "approvals" && approvalCount ? (
                <span className="nav-badge">
                  {approvalCount}
                  <span className="sr-only"> pending</span>
                </span>
              ) : null}
            </button>
          );
        })}
      </nav>

      <div className="sidebar-foot">
        <div className="health-card">
          <div className="health-card-head">
            <span className={`dot ${health?.status === "ok" ? "dot-ok" : "dot-bad"}`} aria-hidden />
            <strong>{health ? (health.status === "ok" ? "Running normally" : "Needs attention") : error ? "Not available" : "Connecting…"}</strong>
          </div>
          {health && (
            <dl className="facts">
              <div>
                <dt>Assistant</dt>
                <dd>
                  {providerParts(health.provider).map((part, index) => (
                    <span key={`${part.label}-${index}`}>
                      {index > 0 && " + "}
                      {part.label}

                    </span>
                  ))}
                  {!health.provider_healthy && <span className="pill pill-failed">not responding</span>}
                </dd>
              </div>
              <div>
                <dt>Saved records</dt>
                <dd>{health.database ? "available" : "unavailable"}</dd>
              </div>
              <div>
                <dt>Saved on</dt>
                <dd>
                  {health.shared_store
                    ? "shared across servers"
                    : health.serverless
                      ? "this server only"
                      : "this device"}
                  {!health.shared_store && (
                    <span className="muted small storage-note">
                      {health.serverless ? "cleared when idle" : "kept between visits"}
                    </span>
                  )}
                </dd>
              </div>
              <div>
                <dt>Requests in progress</dt>
                <dd>
                  {health.queue_pending} waiting
                  {health.queue_running ? ` · ${health.queue_running} in progress` : ""}
                  {health.queue_stale ? (
                    <span className="pill pill-failed">{health.queue_stale} stuck</span>
                  ) : null}
                </dd>
              </div>

            </dl>
          )}
          {error && <p className="sidebar-error">{error}</p>}
        </div>

      </div>
    </aside>
  );
}
