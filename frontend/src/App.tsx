import { lazy, Suspense, useCallback, useEffect, useRef, useState } from "react";
import { api } from "./api";
import type { Health, TaskView } from "./types";
import Sidebar from "./components/Sidebar";
import { Spinner, relativeTime } from "./components/ui";
import { IconAlert, IconMoon, IconPlus, IconRefresh, IconSun } from "./icons";
import { ToastProvider, useToast } from "./hooks/useToast";

const Guide = lazy(() => import("./components/Guide"));
const NewRequest = lazy(() => import("./components/NewRequest"));
const Approvals = lazy(() => import("./components/Approvals"));
const Activity = lazy(() => import("./components/Activity"));
const Evaluation = lazy(() => import("./components/Evaluation"));

export type Tab = "guide" | "request" | "approvals" | "activity" | "evaluation";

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
  activity: {
    title: "Activity",
    description: "One timeline of every request and approval decision, with totals at the top.",
  },
  evaluation: {
    title: "Evaluation",
    description: "Run the fixed suite and compare routing, guardrails and cost across providers.",
  },
};

const TAB_IDS = Object.keys(SECTIONS) as Tab[];

/** One browser tab's conversation; cleared by New session. */
const SESSION_KEY = "support-ops:session";

/** Sections that were folded into Activity keep their old links working. */
const LEGACY_TABS: Record<string, Tab> = {
  tasks: "activity",
  memory: "activity",
  jobs: "activity",
};

function tabFromHash(): Tab {
  const value = window.location.hash.replace(/^#\/?/, "");
  const next = LEGACY_TABS[value] ?? value;
  return TAB_IDS.includes(next as Tab) ? (next as Tab) : "request";
}

function TabFallback() {
  return (
    <div className="card" aria-busy="true">
      <Spinner label="Loading section…" />
    </div>
  );
}

function Console() {
  const [tab, setTab] = useState<Tab>(tabFromHash);
  const [activated, setActivated] = useState<Set<Tab>>(() => new Set([tabFromHash()]));
  const [health, setHealth] = useState<Health | null>(null);
  const [healthError, setHealthError] = useState<string | null>(null);
  const [checking, setChecking] = useState(true);
  const [checkedAt, setCheckedAt] = useState<Date | null>(null);
  const [userId, setUserId] = useState("cust_001");
  const [caseId, setCaseId] = useState("");
  const [task, setTask] = useState<TaskView | null>(null);
  const [approvalCount, setApprovalCount] = useState<number | null>(null);
  // One counter that every tab watches, so a single Refresh keeps the whole
  // console in step instead of each panel refreshing on its own.
  const [refreshSignal, setRefreshSignal] = useState(0);
  // Changing this remounts the panels, which is how "New session" drops every
  // piece of tab-local state (lists, forms, open task detail).
  const [sessionKey, setSessionKey] = useState(0);
  const taskRef = useRef<TaskView | null>(null);
  const toast = useToast();

  // The ref is updated in the same tick as the state so a refresh triggered by
  // a just-created task never re-reads the previous one.
  const applyTask = useCallback((next: TaskView | null) => {
    taskRef.current = next;
    setTask(next);
  }, []);

  useEffect(() => {
    taskRef.current = task;
  }, [task]);

  // Restore this tab's conversation after a reload. The stored id is re-fetched
  // so the console shows current state, not a stale snapshot.
  const restored = useRef(false);
  useEffect(() => {
    let cancelled = false;
    try {
      const raw = sessionStorage.getItem(SESSION_KEY);
      if (raw) {
        const saved = JSON.parse(raw) as {
          taskId?: string | null;
          userId?: string;
          caseId?: string;
        };
        if (saved.userId) setUserId(saved.userId);
        if (typeof saved.caseId === "string") setCaseId(saved.caseId);
        if (saved.taskId) {
          void api<TaskView>(`/tasks/${saved.taskId}`)
            .then((view) => {
              if (!cancelled) applyTask(view);
            })
            .catch(() => {
              // A serverless instance can forget tasks on a cold start.
              try {
                sessionStorage.removeItem(SESSION_KEY);
              } catch {
                /* ignore */
              }
            });
        }
      }
    } catch {
      /* corrupt or unavailable storage: start clean */
    }
    restored.current = true;
    return () => {
      cancelled = true;
    };
  }, [applyTask]);

  useEffect(() => {
    if (!restored.current) return;
    try {
      sessionStorage.setItem(
        SESSION_KEY,
        JSON.stringify({ taskId: task?.task_id ?? null, userId, caseId }),
      );
    } catch {
      /* ignore */
    }
  }, [task?.task_id, userId, caseId]);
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
    // Keep the browser chrome (mobile address bar) in step with the console.
    document
      .querySelector('meta[name="theme-color"]')
      ?.setAttribute("content", theme === "dark" ? "#0f1117" : "#f4f5f9");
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
    const current = taskRef.current;
    const [healthResult, approvalsResult, taskResult] = await Promise.allSettled([
      api<Health>("/health"),
      api<unknown[]>("/approvals/pending"),
      // Keep the open conversation in step too (for example after an approval
      // is decided on another tab).
      current ? api<TaskView>(`/tasks/${current.task_id}`) : Promise.resolve(null),
    ]);

    if (healthResult.status === "fulfilled") {
      setHealth(healthResult.value);
      setHealthError(null);
    } else {
      setHealth(null);
      setHealthError((healthResult.reason as Error).message);
    }
    setApprovalCount(approvalsResult.status === "fulfilled" ? approvalsResult.value.length : null);
    if (
      taskResult.status === "fulfilled" &&
      taskResult.value &&
      current &&
      taskRef.current?.task_id === current.task_id
    ) {
      applyTask(taskResult.value);
    }
    if (!silent) setChecking(false);
    setCheckedAt(new Date());
  }, [applyTask]);

  const onRefresh = useCallback(() => {
    setRefreshSignal((current) => current + 1);
    void refresh();
  }, [refresh]);

  /** A clean console: no open conversation, no cached lists, default context. */
  const startNewSession = useCallback(() => {
    try {
      sessionStorage.removeItem(SESSION_KEY);
    } catch {
      /* ignore */
    }
    applyTask(null);
    setUserId("cust_001");
    setCaseId("");
    setSessionKey((current) => current + 1);
    setActivated(new Set<Tab>(["request"]));
    setTab("request");
    if (window.location.hash !== "#/request") {
      window.history.replaceState(null, "", "#/request");
    }
    setRefreshSignal((current) => current + 1);
    void refresh();
    toast.push("New session started — previous chat and tab state cleared.", "info");
  }, [applyTask, refresh, toast]);

  useEffect(() => {
    void refresh();
    const timer = window.setInterval(() => void refresh(true), 30000);
    return () => window.clearInterval(timer);
  }, [refresh]);

  useEffect(() => {
    function sync() {
      const next = tabFromHash();
      setTab(next);
      setActivated((prev) => {
        if (prev.has(next)) return prev;
        const updated = new Set(prev);
        updated.add(next);
        return updated;
      });
    }
    window.addEventListener("hashchange", sync);
    return () => window.removeEventListener("hashchange", sync);
  }, []);

  const selectTab = useCallback((next: Tab) => {
    setTab(next);
    setActivated((prev) => {
      if (prev.has(next)) return prev;
      const updated = new Set(prev);
      updated.add(next);
      return updated;
    });
    if (window.location.hash !== `#/${next}`) {
      window.history.replaceState(null, "", `#/${next}`);
    }
  }, []);

  const section = SECTIONS[tab];

  function renderTab(t: Tab, active: boolean) {
    switch (t) {
      case "guide":
        return <Guide />;
      case "request":
        return (
                      <NewRequest
              userId={userId}
              caseId={caseId}
              task={task}
              onTask={(next) => {
                applyTask(next);
                if (next) {
                  // A new or updated task can create/decide an approval, so sync
                  // the badge and any open tab immediately.
                  setRefreshSignal((current) => current + 1);
                  void refresh();
                }
              }}
              onUserChange={setUserId}
              onCaseChange={setCaseId}
            />
        );
      case "approvals":
        return (
          <Approvals
            active={active}
            refreshSignal={refreshSignal}
            onDecided={() => {
              setRefreshSignal((current) => current + 1);
              void refresh();
            }}
          />
        );
      case "activity":
        return (
          <Activity
            active={active}
            refreshSignal={refreshSignal}
            onOpenTask={(next) => {
              applyTask(next);
              // The request tab reuses the shared context bar, so carry the
              // task's own user and case across instead of showing another one.
              setUserId(next.user_id);
              setCaseId(next.case_id);
              selectTab("request");
            }}
          />
        );
      case "evaluation":
        return (
          <Evaluation
            serverless={Boolean(health?.serverless)}
            providers={health?.eval_providers ?? []}
          />
        );
      default:
        return null;
    }
  }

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
                onClick={onRefresh}
                disabled={checking}
                title="Refresh every tab, the health card and the approval count"
              >
                {checking ? <Spinner /> : <IconRefresh size={15} />}
                <span>Refresh</span>
              </button>
              <button
                className="btn btn-ghost"
                onClick={startNewSession}
                title="Start a new session: clears the open conversation, context and tab state"
              >
                <IconPlus size={15} />
                <span>New session</span>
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

          {TAB_IDS.map((t) => {
            if (!activated.has(t)) return null;
            const active = t === tab;
            return (
              <section
                key={`${t}-${sessionKey}`}
                className="panel panel-enter"
                id={`panel-${t}`}
                role="tabpanel"
                aria-labelledby={`nav-${t}`}
                aria-hidden={!active}
                style={active ? undefined : { display: "none" }}
              >
                <Suspense fallback={<TabFallback />}>{renderTab(t, active)}</Suspense>
              </section>
            );
          })}

          <footer className="footer">
            <span>
              Refund threshold and policy values are illustrative. All customers, invoices and
              refunds are synthetic.
            </span>
            <span>Auto-refreshes every 30s · Refresh syncs every tab.</span>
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
