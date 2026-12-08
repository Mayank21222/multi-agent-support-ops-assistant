import { useCallback, useEffect, useRef, useState } from "react";
import { api } from "../api";
import type { MemoryFact } from "../types";
import { useToast } from "../hooks/useToast";
import {
  Card,
  Empty,
  ErrorBanner,
  Labeled,
  Spinner,
  TableSkeleton,
  relativeTime,
} from "./ui";

export default function Memory({ userId, onUserChange, active = true, refreshSignal = 0 }: {
  userId: string;
  onUserChange: (value: string) => void;
  /** Re-fetch when the tab becomes visible; the panel itself stays mounted. */
  active?: boolean;
  /** Global Refresh counter shared by every tab. */
  refreshSignal?: number;
}) {
  const [allScopes, setAllScopes] = useState(true);
  const [facts, setFacts] = useState<MemoryFact[]>([]);
  const [key, setKey] = useState("contact_preference");
  const [value, setValue] = useState("email");
  const [caseId, setCaseId] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [busy, setBusy] = useState<"save" | "clear-user" | "clear-case" | null>(null);
  const [confirming, setConfirming] = useState<"clear-user" | "clear-case" | null>(null);
  const toast = useToast();

  const load = useCallback(async () => {
    // The API requires a 3+ character user id; asking with a shorter one only
    // produces a 422 that would masquerade as a memory error.
    if (userId.trim().length < 3) {
      setFacts([]);
      setError(null);
      return;
    }
    setLoading(true);
    try {
      setFacts(
        await api<MemoryFact[]>(
          `/memory/${encodeURIComponent(userId.trim())}?all_scopes=${allScopes ? "true" : "false"}`,
        ),
      );
      setError(null);
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setLoading(false);
    }
  }, [userId, allScopes]);

  const seen = useRef<{ active: boolean; signal: number } | null>(null);
  useEffect(() => {
    const last = seen.current;
    const signalChanged = last !== null && last.signal !== refreshSignal;
    seen.current = { active, signal: refreshSignal };
    if (!active && !signalChanged) return;
    const timer = window.setTimeout(() => void load(), 250);
    return () => window.clearTimeout(timer);
  }, [load, active, refreshSignal]);

  async function save() {
    setBusy("save");
    setError(null);
    try {
      await api<MemoryFact>(`/memory/${encodeURIComponent(userId.trim())}`, {
        method: "POST",
        body: JSON.stringify({ key: key.trim(), value: value.trim(), case_id: caseId.trim() || null }),
      });
      toast.push(`Saved "${key}" for ${userId}.`, "success");
      await load();
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setBusy(null);
    }
  }

  async function clear(scope: "clear-user" | "clear-case") {
    setBusy(scope);
    setError(null);
    try {
      const query = scope === "clear-case" && caseId.trim() ? `?case_id=${encodeURIComponent(caseId.trim())}` : "";
      const result = await api<{ deleted: number }>(
        `/memory/${encodeURIComponent(userId.trim())}${query}`,
        { method: "DELETE" },
      );
      toast.push(`Deleted ${result.deleted} fact${result.deleted === 1 ? "" : "s"}.`, "success");
      setConfirming(null);
      await load();
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setBusy(null);
    }
  }

  const userFacts = facts.filter((fact) => fact.case_id === null);
  const caseFacts = facts.filter((fact) => fact.case_id !== null);
  const canSave = key.trim().length > 0 && value.trim().length > 0 && userId.trim().length >= 3;

  return (
    <Card
      title="Persistent memory"
      subtitle="Facts are stored per user and per case, and never leak across cases."
    >
      <div className="row">
        <Labeled
          label="User id"
          hint={userId.trim().length < 3 ? "needs 3+ characters" : "3+ characters"}
        >
          <input value={userId} onChange={(event) => onUserChange(event.target.value)} />
        </Labeled>
        <label className="checkbox">
          <input
            type="checkbox"
            checked={allScopes}
            onChange={(event) => setAllScopes(event.target.checked)}
          />
          Include all cases
        </label>
      </div>

      <ErrorBanner message={error} />

      {loading && facts.length === 0 ? (
        <TableSkeleton rows={3} columns={5} />
      ) : facts.length === 0 ? (
        <Empty>
          No memory for this user. Facts are written automatically by the memory worker when a
          request says something durable, or manually below.
        </Empty>
      ) : (
        <>
          <div className="memory-summary muted small">
            {facts.length} fact{facts.length === 1 ? "" : "s"} · {userFacts.length} at user scope ·{" "}
            {caseFacts.length} at case scope
          </div>
          <div className="table-wrap">
            <table className="table">
              <thead>
                <tr>
                  <th>Key</th>
                  <th>Value</th>
                  <th>Scope</th>
                  <th>Category</th>
                  <th>Updated</th>
                </tr>
              </thead>
              <tbody>
                {facts.map((fact) => (
                  <tr key={fact.fact_id}>
                    <td>
                      <code>{fact.key}</code>
                    </td>
                    <td>{fact.value}</td>
                    <td>{fact.case_id ?? "user"}</td>
                    <td>{fact.category}</td>
                    <td title={fact.updated_at}>{relativeTime(fact.updated_at)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </>
      )}

      <hr />
      <div className="row">
        <Labeled label="Key" hint="letters, digits, _ . -">
          <input value={key} onChange={(event) => setKey(event.target.value)} />
        </Labeled>
        <Labeled label="Value">
          <input value={value} onChange={(event) => setValue(event.target.value)} />
        </Labeled>
        <Labeled label="Case id" hint="blank = user scope">
          <input value={caseId} onChange={(event) => setCaseId(event.target.value)} />
        </Labeled>
        <button className="btn btn-primary" onClick={() => void save()} disabled={!canSave || busy !== null}>
          {busy === "save" ? <Spinner label="Saving…" /> : "Save fact"}
        </button>
      </div>

      <div className="danger-zone">
        <div>
          <strong className="small">Delete memory</strong>
          <p className="muted small">
            Case-scoped delete uses the case id above ({caseId.trim() || "not set"}).
          </p>
        </div>
        <div className="inline-form">
          {confirming === "clear-case" ? (
            <>
              <button className="btn btn-reject" onClick={() => void clear("clear-case")} disabled={busy !== null || !caseId.trim()}>
                {busy === "clear-case" ? <Spinner /> : `Confirm delete case ${caseId.trim()}`}
              </button>
              <button className="btn" onClick={() => setConfirming(null)}>
                Cancel
              </button>
            </>
          ) : (
            <button
              className="btn"
              onClick={() => setConfirming("clear-case")}
              disabled={!caseId.trim() || busy !== null}
            >
              Delete case facts
            </button>
          )}
          {confirming === "clear-user" ? (
            <>
              <button className="btn btn-reject" onClick={() => void clear("clear-user")} disabled={busy !== null}>
                {busy === "clear-user" ? <Spinner /> : `Confirm delete all for ${userId}`}
              </button>
              <button className="btn" onClick={() => setConfirming(null)}>
                Cancel
              </button>
            </>
          ) : (
            <button className="btn" onClick={() => setConfirming("clear-user")} disabled={busy !== null}>
              Delete all for this user
            </button>
          )}
        </div>
      </div>
    </Card>
  );
}
