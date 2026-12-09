import { lazy, Suspense, useCallback, useEffect, useRef, useState } from "react";
import { api, getApiKey, setApiKey } from "./api";
import { clearSession } from "./session";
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
    description: "The seven simple steps, the sample data, and five examples to try.",
  },
  request: {
    title: "New request",
    description:
      "Send a customer message and read the reply, with progress details if you want them.",
  },
  approvals: {
    title: "Approvals",
    description: "Larger refunds wait here until a person decides. Nothing is sent without you.",
  },
  activity: {
    title: "Activity",
    description: "Every request and approval decision in this session, newest first.",
  },
};

const TAB_IDS = Object.keys(SECTIONS) as Tab[];

// A full page load (browser refresh) always starts a brand-new session: nothing
// is restored from a previous visit, so activity, approvals and the conversation
// are cleared instead of carried over. The in-app Refresh button still syncs.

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
  const [userId, setUserId] = useState("cust_001");
  const [caseId, setCaseId] = useState("");
  // Every request and reply in this browser session, oldest first.
  const [thread, setThread] = useState<TaskView[]>([]);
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
  const [keyDialogOpen, setKeyDialogOpen] = useState(false);
  const [keyDraft, setKeyDraft] = useState("");
  const keyInputRef = useRef<HTMLInputElement>(null);
  const threadRef = useRef<TaskView[]>([]);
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

  const refresh = useCallback(
    async (silent = false) => {
      const seq = ++refreshSeq.current;
      if (!silent) setChecking(true);
      const current = threadRef.current;
      // Attach the rejection handler immediately. Awaiting the health and
      // approvals calls first would leave these task promises briefly
      // unhandled, and a serverless 404 for a task owned by another instance
      // then surfaces as a real "uncaught (in promise)" page error.
      const taskResultsPromise = Promise.allSettled(
        current.map((item) => api<TaskView>(`/tasks/${item.task_id}`)),
      );
      const [healthResult, approvalsResult] = await Promise.allSettled([
        api<Health>("/health"),
        api<unknown[]>("/approvals/pending"),
      ]);
      const taskResults = await taskResultsPromise;

      // A newer sync (live poll or another click) already owns the UI.
      if (seq !== refreshSeq.current) {
        if (!silent) setChecking(false);
        return;
      }

      if (healthResult.status === "fulfilled") {
        setHealth(healthResult.value);
        setHealthError(null);
        setCheckedAt(new Date());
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
    toast.push("New session started — the conversation and context on screen were cleared.", "info");
  }, [applyTask, refresh, toast]);

  useEffect(() => {
    // A browser refresh starts a new session. Remove a conversation left by an
    // older build that still wrote one to localStorage, then sync.
    clearSession();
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

  // A serverless request can land on an instance that never saw this task, so
  // the live approvals list may be empty even though the open conversation
  // still has a pending approval. Never under-report the badge.
  const knownPending = thread.filter(
    (item) => item.status === "waiting_for_approval" && item.approval?.status === "pending",
  ).length;
  const badgeCount =
    approvalCount === null ? knownPending || null : Math.max(approvalCount, knownPending);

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
            onTask={(next) => {
              applyTask(next);
              void refresh();
            }}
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
        approvalCount={badgeCount}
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
                className="btn btn-ghost"
                onClick={() => {
                  setKeyDraft(getApiKey() ?? "");
                  setKeyDialogOpen(true);
                }}
                title="Set the API key for this tab (overrides the build-time key)"
              >
                <span>Key</span>
              </button>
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
                title="Sync every tab with the latest updates — keeps this conversation, never clears it"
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
              {checkedAt && (
                <span className="tiny muted">
                  checked <time dateTime={checkedAt.toISOString()}>{relativeTime(checkedAt.toISOString())}</time>
                </span>
              )}
            </div>
          </header>

          {keyDialogOpen && (
            <div
              className="banner"
              role="dialog"
              aria-modal="true"
              aria-label="API key for this tab"
              onKeyDown={(event) => {
                if (event.key === "Escape") {
                  setKeyDialogOpen(false);
                }
              }}
            >
              <span>
                <strong>API key for this tab.</strong> Stored in sessionStorage only; leave blank to
                use the build-time key (if any).
              </span>
              <input
                type="password"
                value={keyDraft}
                ref={keyInputRef}
                autoFocus
                onChange={(event) => setKeyDraft(event.target.value)}
                placeholder="paste API key"
                style={{ width: "100%", marginTop: "0.5rem" }}
                autoComplete="off"
              />
              <div className="inline-form" style={{ marginTop: "0.5rem" }}>
                <button
                  className="btn btn-primary"
                  onClick={() => {
                    setApiKey(keyDraft);
                    setKeyDialogOpen(false);
                    toast.push("API key saved for this tab.", "info");
                  }}
                >
                  Save
                </button>
                <button
                  className="btn"
                  onClick={() => {
                    setApiKey(null);
                    setKeyDraft("");
                    setKeyDialogOpen(false);
                    toast.push("API key cleared for this tab.", "info");
                  }}
                >
                  Clear
                </button>
                <button className="btn btn-ghost" onClick={() => setKeyDialogOpen(false)}>
                  Cancel
                </button>
              </div>
            </div>
          )}

          {health?.serverless && !health?.shared_store && (
            <div className="banner" role="status">
              <span>
                <strong>Instance-local storage.</strong> This deployment keeps tasks, approvals
                and checkpoints on this serverless instance only; a cold start or a
                different instance will not see them. For durability, run the local
                Postgres override (
                <code>docker compose -f docker-compose.yml -f docker-compose.shared.yml up</code>)
                or set <code>SHARED_DATABASE_URL</code>.
              </span>
            </div>
          )}

          {confirmNewSession && (
            <div className="banner banner-warn confirm-clear" role="alert">
              <IconAlert size={16} />
              <span>
                <strong>Start a new session?</strong> This clears the conversation and context on
                screen. Requests and approvals already sent are kept in the history.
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
                The service is running, but some parts are having trouble. Check the status box on
                the left before relying on the results.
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
              The refund limit and policy are illustrative. All customers, invoices and refunds
              are fictional.
            </span>
            <span>
              A browser refresh starts a new session · Refresh only syncs every tab ·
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
