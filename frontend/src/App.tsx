import { lazy, Suspense, useCallback, useEffect, useRef, useState } from "react";
import { api } from "./api";
import { clearSession, loadSession, saveSession } from "./session";
import type { Approval, Health, TaskView } from "./types";
import Sidebar from "./components/Sidebar";
import { Spinner, relativeTime } from "./components/ui";
import { IconAlert, IconMoon, IconPlus, IconRefresh, IconSun } from "./icons";
import { ToastProvider, useToast } from "./hooks/useToast";

const Guide = lazy(() => import("./components/Guide"));
const NewRequest = lazy(() => import("./components/NewRequest"));
const Approvals = lazy(() => import("./components/Approvals"));
const Activity = lazy(() => import("./components/Activity"));

export type Tab = "guide" | "request" | "approvals" | "activity";

const SECTIONS: Record<Tab, { title: string; description: string }> = {
  guide: {
    title: "Guide",
    description: "The seven-step workflow, the synthetic dataset, and five prompts to try.",
  },
  request: {
    title: "New request",
    description:
      "Send customer messages and read every reply, with details on demand. The conversation is saved in this browser.",
  },
  approvals: {
    title: "Approvals",
    description: "High-value refunds wait here until a human decides. Nothing executes without you.",
  },
  activity: {
    title: "Activity",
    description: "One timeline of every request and approval decision, with totals at the top.",
  },
};

const TAB_IDS = Object.keys(SECTIONS) as Tab[];

// Read the saved conversation once, before the console mounts, so every piece
// of state starts from the same snapshot.
const RESTORED = loadSession();

/** Retired sections keep their old links working. */
const LEGACY_TABS: Record<string, Tab> = {
  tasks: "activity",
  memory: "activity",
  jobs: "activity",
  evaluation: "request",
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
  const [userId, setUserId] = useState(RESTORED?.userId ?? "cust_001");
  const [caseId, setCaseId] = useState(RESTORED?.caseId ?? "");
  // Every request and reply in this browser session, oldest first.
  const [thread, setThread] = useState<TaskView[]>(RESTORED?.thread ?? []);
  const [approvalCount, setApprovalCount] = useState<number | null>(null);
  // One counter that every tab watches, so a single Refresh keeps the whole
  // console in step instead of each panel refreshing on its own.
  const [refreshSignal, setRefreshSignal] = useState(0);
  // Changing this remounts the panels, which is how "New session" drops every
  // piece of tab-local state (lists, forms, open task detail).
  const [sessionKey, setSessionKey] = useState(0);
  // Opening a task from Activity scrolls the conversation to it. The nonce
  // makes a second click on the same task scroll again.
  const [focusTaskId, setFocusTaskId] = useState<string | null>(null);
  const [focusNonce, setFocusNonce] = useState(0);
  // Clearing is destructive, so it always asks first.
  const [confirmNewSession, setConfirmNewSession] = useState(false);
  const threadRef = useRef<TaskView[]>(RESTORED?.thread ?? []);
  const announcedRestore = useRef(false);
  // Overlapping polls are possible (5s live poll + manual Refresh); only the
  // newest response may write state, so an older one cannot undo a newer sync.
  const refreshSeq = useRef(0);
  const toast = useToast();

  /** Insert or replace one task in the transcript. `null` clears it. */
  const applyTask = useCallback((next: TaskView | null) => {
    if (!next) {
      threadRef.current = [];
      setThread([]);
      return;
    }
    const existing = threadRef.current;
    const index = existing.findIndex((item) => item.task_id === next.task_id);
    const updated =
      index === -1
        ? [...existing, next]
        : existing.map((item) => (item.task_id === next.task_id ? next : item));
    threadRef.current = updated;
    setThread(updated);
  }, []);

  /**
   * Bring one task from Activity into the conversation. It is merged, never
   * substituted: opening an old row must not throw away the exchanges already
   * saved in this browser.
   */
  const focusTask = useCallback((next: TaskView) => {
    const existing = threadRef.current;
    const updated = existing.some((item) => item.task_id === next.task_id)
      ? existing.map((item) => (item.task_id === next.task_id ? next : item))
      : [...existing, next];
    threadRef.current = updated;
    setThread(updated);
    setFocusTaskId(next.task_id);
    setFocusNonce((current) => current + 1);
  }, []);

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

  // Mirror the open conversation into this browser. Refresh only merges newer
  // server data into it; it never clears anything.
  useEffect(() => {
    saveSession({ userId, caseId, thread, savedAt: new Date().toISOString() });
  }, [userId, caseId, thread]);

  useEffect(() => {
    if (announcedRestore.current) return;
    announcedRestore.current = true;
    const count = RESTORED?.thread.length ?? 0;
    if (count > 0) {
      toast.push(
        `Session restored — ${count} ${count === 1 ? "exchange" : "exchanges"} from this browser.`,
        "info",
      );
    }
  }, [toast]);

  const refresh = useCallback(
    async (silent = false) => {
      const seq = ++refreshSeq.current;
      if (!silent) setChecking(true);
      const current = threadRef.current;
      const taskPromises = current.map((item) => api<TaskView>(`/tasks/${item.task_id}`));
      const [healthResult, approvalsResult] = await Promise.allSettled([
        api<Health>("/health"),
        api<unknown[]>("/approvals/pending"),
      ]);
      const taskResults = await Promise.allSettled(taskPromises);

      // A newer sync (live poll or another click) already owns the UI.
      if (seq !== refreshSeq.current) {
        if (!silent) setChecking(false);
        return;
      }

      if (healthResult.status === "fulfilled") {
        setHealth(healthResult.value);
        setHealthError(null);
      } else {
        setHealth(null);
        setHealthError((healthResult.reason as Error).message);
        if (!silent) {
          toast.push(
            "Refresh could not reach the API. The conversation saved in this browser is untouched.",
            "error",
          );
        }
      }
      setApprovalCount(approvalsResult.status === "fulfilled" ? approvalsResult.value.length : null);

      const fresh = new Map<string, TaskView>();
      taskResults.forEach((result) => {
        if (result.status === "fulfilled") fresh.set(result.value.task_id, result.value);
      });
      if (fresh.size > 0) {
        const merged = threadRef.current.map((item) => {
          const server = fresh.get(item.task_id);
          if (!server) return item;
          // A partial or cold read must not walk a finished answer backwards.
          if (item.status === "completed" && server.status === "running") return item;
          // Nor may an older snapshot replace a newer local copy.
          const localAt = new Date(item.updated_at).getTime();
          const serverAt = new Date(server.updated_at).getTime();
          if (!Number.isNaN(localAt) && !Number.isNaN(serverAt) && serverAt < localAt) {
            return item;
          }
          return server;
        });
        threadRef.current = merged;
        setThread(merged);
      }

      if (!silent) setChecking(false);
      setCheckedAt(new Date());
    },
    [toast],
  );

  /** Sync every tab with the server, including the open transcript. */
  const onRefresh = useCallback(() => {
    setRefreshSignal((current) => current + 1);
    void refresh();
  }, [refresh]);

  /** Ask before discarding the saved conversation. */
  const requestNewSession = useCallback(() => setConfirmNewSession(true), []);

  /** A clean console: no conversation, no cached lists, default context. */
  const startNewSession = useCallback(() => {
    clearSession();
    applyTask(null);
    setUserId("cust_001");
    setCaseId("");
    setFocusTaskId(null);
    setConfirmNewSession(false);
    setSessionKey((current) => current + 1);
    setActivated(new Set<Tab>(["request"]));
    setTab("request");
    if (window.location.hash !== "#/request") {
      window.history.replaceState(null, "", "#/request");
    }
    setRefreshSignal((current) => current + 1);
    void refresh();
    toast.push("New session started — the conversation and tab state were cleared.", "info");
  }, [applyTask, refresh, toast]);

  useEffect(() => {
    void refresh();
    // Background sync only while the page is visible; returning to the tab
    // syncs immediately, so time away never leaves stale data on screen.
    const timer = window.setInterval(() => {
      if (!document.hidden) void refresh(true);
    }, 30000);
    const onVisible = () => {
      if (!document.hidden) void refresh(true);
    };
    document.addEventListener("visibilitychange", onVisible);
    return () => {
      window.clearInterval(timer);
      document.removeEventListener("visibilitychange", onVisible);
    };
  }, [refresh]);

  // While something is still running or waiting on a person, pull the latest
  // state every few seconds so replies appear without anyone pressing Refresh.
  const hasLiveTask = thread.some(
    (item) => item.status === "running" || item.status === "waiting_for_approval",
  );

  useEffect(() => {
    if (!hasLiveTask) return;
    const timer = window.setInterval(() => {
      if (!document.hidden) void refresh(true);
    }, 5000);
    return () => window.clearInterval(timer);
  }, [hasLiveTask, refresh]);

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
            thread={thread}
            userId={userId}
            caseId={caseId}
            focusTaskId={focusTaskId}
            focusNonce={focusNonce}
            onTask={(next) => {
              applyTask(next);
              // A new or updated task can create/decide an approval, so sync
              // the badge and any open tab immediately.
              setConfirmNewSession(false);
              setRefreshSignal((current) => current + 1);
              void refresh();
            }}
            onNewSession={requestNewSession}
            onUserChange={setUserId}
            onCaseChange={setCaseId}
          />
        );
      case "approvals":
        return (
          <Approvals
            active={active}
            refreshSignal={refreshSignal}
            knownApprovals={thread
              .filter((item) => item.status === "waiting_for_approval" && item.approval?.status === "pending")
              .map((item) => item.approval as Approval)}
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
            knownTasks={thread}
            onOpenTask={(next) => {
              focusTask(next);
              // The request tab reuses the shared context bar, so carry the
              // task's own user and case across instead of showing another one.
              setUserId(next.user_id);
              setCaseId(next.case_id);
              selectTab("request");
            }}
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
                title="Sync every tab with the server — keeps this conversation, never clears it"
              >
                {checking ? <Spinner /> : <IconRefresh size={15} />}
                <span>Refresh</span>
              </button>
              <button
                className="btn btn-ghost"
                onClick={requestNewSession}
                title="Start a new session: asks first, then clears the saved conversation and context"
              >
                <IconPlus size={15} />
                <span>New session</span>
              </button>
              {checkedAt && <span className="tiny muted">updated {relativeTime(checkedAt.toISOString())}</span>}
            </div>
          </header>

          {confirmNewSession && (
            <div className="banner banner-warn confirm-clear" role="alert">
              <IconAlert size={16} />
              <span>
                <strong>Start a new session?</strong> This clears the conversation and context saved
                in this browser. Tasks and approvals already on the server stay on the server.
              </span>
              <div className="inline-form">
                <button className="btn btn-reject" onClick={startNewSession}>
                  Clear and start
                </button>
                <button className="btn" onClick={() => setConfirmNewSession(false)}>
                  Keep conversation
                </button>
              </div>
            </div>
          )}

          {health?.status === "degraded" && (
            <div className="banner banner-warn" role="alert">
              <IconAlert size={16} />
              <span>
                The API is running but one dependency is degraded. Check the provider, database and
                checkpointer status before trusting results.
              </span>
            </div>
          )}

          {health?.serverless && (
            <div className="banner banner-warn" role="alert">
              <IconAlert size={16} />
              <span>
                <strong>Serverless demo.</strong> Tasks, approvals and memory live in this function
                instance and reset on a cold start. Run the app with Docker or a persistent database
                for durable use.
              </span>
            </div>
          )}

          {health?.auth_mode === "demo" && (
            <div className="banner banner-warn" role="alert">
              <IconAlert size={16} />
              <span>
                <strong>No API key configured.</strong> Identity headers only scope data; they do not
                authenticate anyone. Do not enter real customer data.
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
            <span>
              Conversation saved in this browser — reload restores it · Refresh only syncs every tab ·
              New session clears it.
            </span>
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
