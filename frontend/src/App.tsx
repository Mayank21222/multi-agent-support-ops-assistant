import { useCallback, useEffect, useState } from "react";
import { api } from "./api";
import type { Health, TaskRecord, TaskView } from "./types";
import Approvals from "./components/Approvals";
import Guide from "./components/Guide";
import Evaluation from "./components/Evaluation";
import Jobs from "./components/Jobs";
import Memory from "./components/Memory";
import NewRequest from "./components/NewRequest";
import Sidebar from "./components/Sidebar";
import Tasks from "./components/Tasks";
import { Spinner, relativeTime } from "./components/ui";
import { IconAlert, IconBolt, IconMoon, IconRefresh, IconServer, IconShield, IconSun } from "./icons";
import { ToastProvider } from "./hooks/useToast";

export type Tab = "guide" | "request" | "approvals" | "tasks" | "memory" | "jobs" | "evaluation";

const SECTIONS: Record<Tab, { title: string; description: string }> = {
  guide: {
    title: "Guide",
    description: "A plain-language tour: what this assistant does, what data is loaded, and how to try it.",
  },
  request: {
    title: "New request",
    description: "Send a customer message through the supervisor and watch the routing decision.",
  },
  approvals: {
    title: "Approvals",
    description: "High-value refunds wait here until a human decides. Nothing executes without you.",
  },
  tasks: {
    title: "Tasks",
    description: "Every workflow with its route, worker, trace and approval state.",
  },
  memory: {
    title: "Memory",
    description: "Scoped facts the assistant remembers, isolated per user and per case.",
  },
  jobs: {
    title: "Job queue",
    description: "Durable background work with idempotency, backoff and dead-lettering.",
  },
  evaluation: {
    title: "Evaluation",
    description: "The fixed 41-task suite, with metrics that record the provider that produced them.",
  },
};

const TAB_IDS = Object.keys(SECTIONS) as Tab[];

function tabFromHash(): Tab {
  const value = window.location.hash.replace(/^#\/?/, "");
  return TAB_IDS.includes(value as Tab) ? (value as Tab) : "request";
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
  const [recentTasks, setRecentTasks] = useState<TaskRecord[]>([]);
  const [theme, setTheme] = useState<"light" | "dark">(() => {
    try {
      const stored = localStorage.getItem("theme");
      if (stored === "light" || stored === "dark") return stored;
    } catch {
      /* ignore */
    }
    return window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
  });

  useEffect(() => {
    document.documentElement.dataset.theme = theme;
    try {
      localStorage.setItem("theme", theme);
    } catch {
      /* ignore */
    }
  }, [theme]);

  const onToggleTheme = useCallback(
    () => setTheme((current) => (current === "dark" ? "light" : "dark")),
    [],
  );

  const refresh = useCallback(async (silent = false) => {
    if (!silent) setChecking(true);
    const [healthResult, approvalsResult, tasksResult] = await Promise.allSettled([
      api<Health>("/health"),
      api<unknown[]>("/approvals/pending"),
      api<TaskRecord[]>("/tasks?limit=100"),
    ]);

    if (healthResult.status === "fulfilled") {
      setHealth(healthResult.value);
      setHealthError(null);
    } else {
      setHealth(null);
      setHealthError((healthResult.reason as Error).message);
    }
    setApprovalCount(approvalsResult.status === "fulfilled" ? approvalsResult.value.length : null);
    setRecentTasks(tasksResult.status === "fulfilled" ? tasksResult.value : []);
    if (!silent) setChecking(false);
    setCheckedAt(new Date());
  }, []);

  useEffect(() => {
    void refresh();
    const timer = window.setInterval(() => void refresh(true), 30000);
    return () => window.clearInterval(timer);
  }, [refresh]);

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

  const section = SECTIONS[tab];
  const bundledProvider = health?.provider ?? "";
  const providerName = bundledProvider.replace(/\+(rulebased-fallback)$/, "");
  const [providerKind, ...providerRest] = providerName.split(":");
  const providerModel = providerRest.join(":").replace(/\+rulebased-fallback$/, "");
  const providerDegraded = bundledProvider.endsWith("+rulebased-fallback");
  const completed = recentTasks.filter((item) => item.status === "completed").length;
  const waiting = recentTasks.filter(
    (item) =>
      item.status === "waiting_for_approval" || item.status === "waiting_for_clarification",
  ).length;
  const completionRate = recentTasks.length
    ? Math.round((completed / recentTasks.length) * 100)
    : null;

  return (
    <div className="app">
      <Sidebar
        health={health}
        error={healthError}
        tab={tab}
        onSelect={selectTab}
        approvalCount={approvalCount}
      />

      <main className="main">
        <div className="main-inner">
          <header className="section-head">
            <div>
              <span className="eyebrow">Support operations</span>
              <h1>{section.title}</h1>
              <p className="muted">{section.description}</p>
            </div>
            <div className="head-actions">
              <button
                className="theme-toggle theme-toggle-compact"
                onClick={onToggleTheme}
                aria-label={`Switch to ${theme === "dark" ? "light" : "dark"} theme`}
                title={`Switch to ${theme === "dark" ? "light" : "dark"} theme`}
              >
                {theme === "dark" ? <IconSun size={15} /> : <IconMoon size={15} />}
              </button>
              <button
                className="btn btn-ghost"
                onClick={() => void refresh()}
                disabled={checking}
                title="Refresh health and counters"
              >
                {checking ? <Spinner /> : <IconRefresh size={15} />}
                <span>Refresh</span>
              </button>
              {checkedAt && <span className="tiny muted">updated {relativeTime(checkedAt.toISOString())}</span>}
            </div>
          </header>

          {health?.status === "degraded" && (
            <div className="banner banner-warn" role="alert">
              <IconAlert size={16} />
              <span>
                The API is running but one dependency is degraded. Check the provider and database
                status before trusting results.
              </span>
            </div>
          )}

          <div className="kpis">
            <button className="kpi" onClick={() => selectTab("approvals")}>
              <span className="kpi-icon kpi-icon-amber">
                <IconShield size={18} />
              </span>
              <span className="kpi-label">Pending approvals</span>
              <span className="kpi-value">{approvalCount ?? "—"}</span>
              <span className="kpi-foot">{approvalCount ? "waiting on a reviewer" : "nothing waiting"}</span>
            </button>

            <button className="kpi" onClick={() => selectTab("tasks")}>
              <span className="kpi-icon kpi-icon-indigo">
                <IconBolt size={18} />
              </span>
              <span className="kpi-label">Tasks tracked</span>
              <span className="kpi-value">{recentTasks.length || "—"}</span>
              <span className="kpi-foot">
                {waiting ? `${waiting} in progress` : "no open workflows"}
              </span>
            </button>

            <button className="kpi" onClick={() => selectTab("tasks")}>
              <span className="kpi-icon kpi-icon-green">
                <svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" strokeWidth="2">
                  <circle cx="12" cy="12" r="9" />
                  <path d="M12 7v5l3 2" strokeLinecap="round" />
                </svg>
              </span>
              <span className="kpi-label">Completion</span>
              <span className="kpi-value">{completionRate === null ? "—" : `${completionRate}%`}</span>
              <span className="kpi-foot">
                {completed} of {recentTasks.length || 0} completed
              </span>
            </button>

            <div className={`kpi kpi-static ${health?.provider_healthy === false || providerDegraded ? "kpi-warn" : ""}`}>
              <span className="kpi-icon kpi-icon-slate">
                <IconServer size={18} />
              </span>
              <span className="kpi-label">Provider</span>
              <span className="kpi-value kpi-value-sm" title={bundledProvider}>
                {providerKind || "offline"}
                {providerModel ? <span className="kpi-model">{providerModel}</span> : null}
              </span>
              <span className="kpi-foot">
                {health ? (health.provider_healthy ? "healthy" : "unhealthy") : "no API connection"}
                {health?.serverless ? " · serverless" : ""}
              </span>
            </div>
          </div>

          <section
            key={tab}
            className="panel panel-enter"
            id={`panel-${tab}`}
            role="tabpanel"
            aria-labelledby={`nav-${tab}`}
          >
            {tab === "guide" && <Guide />}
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
            {tab === "approvals" && <Approvals onDecided={() => void refresh()} />}
            {tab === "tasks" && (
              <Tasks
                onOpenTask={(next) => {
                  setTask(next);
                  selectTab("request");
                }}
              />
            )}
            {tab === "memory" && <Memory userId={userId} onUserChange={setUserId} />}
            {tab === "jobs" && <Jobs />}
            {tab === "evaluation" && (
              <Evaluation
                serverless={Boolean(health?.serverless)}
                providers={health?.eval_providers ?? []}
              />
            )}
          </section>

          <footer className="footer">
            <span>
              Refund threshold and policy values are illustrative. All customers, invoices and
              refunds are synthetic.
            </span>
            <span>Health refreshes every 30s.</span>
          </footer>
        </div>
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
