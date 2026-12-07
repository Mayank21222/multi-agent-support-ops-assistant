import { useCallback, useEffect, useState } from "react";
import { api } from "./api";
import type { Health } from "./types";
import Approvals from "./components/Approvals";
import Evaluation from "./components/Evaluation";
import HealthPanel from "./components/HealthPanel";
import Jobs from "./components/Jobs";
import Memory from "./components/Memory";
import NewRequest from "./components/NewRequest";
import Tasks from "./components/Tasks";

type Tab = "request" | "approvals" | "tasks" | "memory" | "jobs" | "evaluation";

const TABS: { id: Tab; label: string; icon: string }[] = [
  { id: "request", label: "New request", icon: "💬" },
  { id: "approvals", label: "Approvals", icon: "🛂" },
  { id: "tasks", label: "Tasks", icon: "🗂️" },
  { id: "memory", label: "Memory", icon: "🧠" },
  { id: "jobs", label: "Job queue", icon: "⚙️" },
  { id: "evaluation", label: "Evaluation", icon: "📊" },
];

export default function App() {
  const [tab, setTab] = useState<Tab>("request");
  const [health, setHealth] = useState<Health | null>(null);
  const [healthError, setHealthError] = useState<string | null>(null);
  const [loadingHealth, setLoadingHealth] = useState(true);
  const [userId, setUserId] = useState("cust_001");
  const [caseId, setCaseId] = useState("");

  const checkHealth = useCallback(async () => {
    try {
      setHealth(await api<Health>("/health"));
      setHealthError(null);
    } catch (err) {
      setHealth(null);
      setHealthError((err as Error).message);
    } finally {
      setLoadingHealth(false);
    }
  }, []);

  useEffect(() => {
    void checkHealth();
    const timer = window.setInterval(() => void checkHealth(), 20000);
    return () => window.clearInterval(timer);
  }, [checkHealth]);

  return (
    <div className="app">
      <HealthPanel health={health} error={healthError} loading={loadingHealth} />

      <main className="main">
        <header className="masthead">
          <div>
            <h1>Multi-Agent Support &amp; Operations Assistant</h1>
            <p className="muted">
              LangGraph supervisor → billing/technical workers · SQLite checkpoints · human approval
              interrupts · durable job queue. All data is synthetic.
            </p>
          </div>
          <div className="health-chip" title="Live API health">
            <span className={`dot ${health?.status === "ok" ? "dot-ok" : "dot-bad"}`} />
            {health ? health.provider : "API offline"}
          </div>
        </header>

        <nav className="tabs" role="tablist">
          {TABS.map((item) => (
            <button
              key={item.id}
              role="tab"
              aria-selected={tab === item.id}
              className={`tab ${tab === item.id ? "tab-active" : ""}`}
              onClick={() => setTab(item.id)}
            >
              <span aria-hidden>{item.icon}</span> {item.label}
            </button>
          ))}
        </nav>

        <div className="panel">
          {tab === "request" && (
            <NewRequest
              userId={userId}
              caseId={caseId}
              onUserChange={setUserId}
              onCaseChange={setCaseId}
            />
          )}
          {tab === "approvals" && <Approvals />}
          {tab === "tasks" && <Tasks />}
          {tab === "memory" && <Memory defaultUserId={userId} />}
          {tab === "jobs" && <Jobs />}
          {tab === "evaluation" && <Evaluation />}
        </div>

        <footer className="footer">
          <span>
            Refund auto-approval limit and all policy values are illustrative, not real business
            policy.
          </span>
          <span>API health refreshes every 20s.</span>
        </footer>
      </main>
    </div>
  );
}
