import { useCallback, useEffect, useRef, useState } from "react";
import type { KeyboardEvent as ReactKeyboardEvent } from "react";
import { api } from "./api";
import type { Health, TaskView } from "./types";
import Approvals from "./components/Approvals";
import Evaluation from "./components/Evaluation";
import HealthPanel from "./components/HealthPanel";
import Jobs from "./components/Jobs";
import Memory from "./components/Memory";
import NewRequest from "./components/NewRequest";
import Tasks from "./components/Tasks";
import { Spinner, relativeTime } from "./components/ui";
import { ToastProvider } from "./hooks/useToast";

export type Tab = "request" | "approvals" | "tasks" | "memory" | "jobs" | "evaluation";

const TABS: { id: Tab; label: string; icon: string }[] = [
  { id: "request", label: "New request", icon: "💬" },
  { id: "approvals", label: "Approvals", icon: "🛂" },
  { id: "tasks", label: "Tasks", icon: "🗂️" },
  { id: "memory", label: "Memory", icon: "🧠" },
  { id: "jobs", label: "Job queue", icon: "⚙️" },
  { id: "evaluation", label: "Evaluation", icon: "📊" },
];

function tabFromHash(): Tab {
  const value = window.location.hash.replace(/^#\/?/, "");
  return TABS.some((tab) => tab.id === value) ? (value as Tab) : "request";
}

function Console() {
  const [tab, setTab] = useState<Tab>(tabFromHash);
  const [health, setHealth] = useState<Health | null>(null);
  const [healthError, setHealthError] = useState<string | null>(null);
  const [checking, setChecking] = useState(true);
  const [checkedAt, setCheckedAt] = useState<Date | null>(null);
  const [userId, setUserId] = useState("cust_001");
  const [caseId, setCaseId] = useState("");
  const [task, setTask] = useState<TaskView | null>(null);
  const [approvalCount, setApprovalCount] = useState<number | null>(null);
  const tabRefs = useRef<(HTMLButtonElement | null)[]>([]);

  const checkHealth = useCallback(async () => {
    setChecking(true);
    try {
      setHealth(await api<Health>("/health"));
      setHealthError(null);
    } catch (err) {
      setHealth(null);
      setHealthError((err as Error).message);
    } finally {
      setChecking(false);
      setCheckedAt(new Date());
    }
  }, []);

  const countApprovals = useCallback(async () => {
    try {
      const pending = await api<unknown[]>("/approvals/pending");
      setApprovalCount(pending.length);
    } catch {
      setApprovalCount(null);
    }
  }, []);

  useEffect(() => {
    void checkHealth();
    const timer = window.setInterval(() => void checkHealth(), 30000);
    return () => window.clearInterval(timer);
  }, [checkHealth]);

  useEffect(() => {
    void countApprovals();
  }, [countApprovals, tab]);

  useEffect(() => {
    function sync() {
      setTab(tabFromHash());
    }
    window.addEventListener("hashchange", sync);
    return () => window.removeEventListener("hashchange", sync);
  }, []);

  const selectTab = useCallback((next: Tab) => {
    setTab(next);
    if (window.location.hash !== `#/${next}`) {
      window.history.replaceState(null, "", `#/${next}`);
    }
  }, []);

  function onTabKeyDown(event: ReactKeyboardEvent<HTMLButtonElement>, index: number) {
    if (event.key !== "ArrowRight" && event.key !== "ArrowLeft" && event.key !== "Home" && event.key !== "End") {
      return;
    }
    event.preventDefault();
    const last = TABS.length - 1;
    const target =
      event.key === "Home"
        ? 0
        : event.key === "End"
          ? last
          : event.key === "ArrowRight"
            ? (index + 1) % TABS.length
            : (index - 1 + TABS.length) % TABS.length;
    selectTab(TABS[target].id);
    tabRefs.current[target]?.focus();
  }

  const online = health?.status === "ok";

  return (
    <div className="app">
      <HealthPanel health={health} error={healthError} loading={checking && !health} />

      <main className="main">
        <header className="masthead">
          <div>
            <h1>Multi-Agent Support &amp; Operations Assistant</h1>
            <p className="muted">
              LangGraph supervisor → billing/technical workers · SQLite checkpoints · human approval
              interrupts · durable job queue. All data is synthetic.
            </p>
          </div>
          <div className="masthead-actions">
            <div className={`health-chip ${online ? "" : "health-chip-bad"}`} title="Live API health">
              <span className={`dot ${online ? "dot-ok" : "dot-bad"}`} />
              <span>{health ? health.provider : "API offline"}</span>
            </div>
            <button
              className="btn btn-quiet"
              onClick={() => void checkHealth()}
              disabled={checking}
              title="Re-check API health"
            >
              {checking ? <Spinner /> : "Refresh"}
            </button>
            {checkedAt && <span className="muted tiny">checked {relativeTime(checkedAt.toISOString())}</span>}
          </div>
        </header>

        {health?.status === "degraded" && (
          <div className="banner banner-warn" role="alert">
            The API is running but reports a degraded dependency. Check the provider and database
            status in the sidebar before relying on results.
          </div>
        )}

        <nav className="tabs" role="tablist" aria-label="Console sections">
          {TABS.map((item, index) => (
            <button
              key={item.id}
              ref={(node) => {
                tabRefs.current[index] = node;
              }}
              id={`tab-${item.id}`}
              role="tab"
              aria-selected={tab === item.id}
              aria-controls={`panel-${item.id}`}
              tabIndex={tab === item.id ? 0 : -1}
              className={`tab ${tab === item.id ? "tab-active" : ""}`}
              onClick={() => selectTab(item.id)}
              onKeyDown={(event) => onTabKeyDown(event, index)}
            >
              <span aria-hidden>{item.icon}</span> {item.label}
              {item.id === "approvals" && approvalCount ? (
                <span className="count" aria-label={`${approvalCount} pending`}>
                  {approvalCount}
                </span>
              ) : null}
            </button>
          ))}
        </nav>

        <div className="panel" id={`panel-${tab}`} role="tabpanel" aria-labelledby={`tab-${tab}`}>
          {tab === "request" && (
            <NewRequest
              userId={userId}
              caseId={caseId}
              task={task}
              onTask={setTask}
              onUserChange={setUserId}
              onCaseChange={setCaseId}
            />
          )}
          {tab === "approvals" && <Approvals onDecided={() => void countApprovals()} />}
          {tab === "tasks" && <Tasks onOpenTask={(next) => { setTask(next); selectTab("request"); }} />}
          {tab === "memory" && <Memory userId={userId} onUserChange={setUserId} />}
          {tab === "jobs" && <Jobs />}
          {tab === "evaluation" && <Evaluation serverless={Boolean(health?.serverless)} />}
        </div>

        <footer className="footer">
          <span>
            Refund auto-approval limit and all policy values are illustrative, not real business
            policy.
          </span>
          <span>API health refreshes every 30s.</span>
        </footer>
      </main>
    </div>
  );
}

export default function App() {
  return (
    <ToastProvider>
      <Console />
    </ToastProvider>
  );
}
