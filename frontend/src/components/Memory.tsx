import { useCallback, useEffect, useState } from "react";
import { api } from "../api";
import type { MemoryFact } from "../types";
import { Card, Empty, ErrorBanner, Labeled, Notice, timestamp } from "./ui";

export default function Memory({ defaultUserId }: { defaultUserId: string }) {
  const [userId, setUserId] = useState(defaultUserId);
  const [allScopes, setAllScopes] = useState(true);
  const [facts, setFacts] = useState<MemoryFact[]>([]);
  const [key, setKey] = useState("contact_preference");
  const [value, setValue] = useState("email");
  const [caseId, setCaseId] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [flash, setFlash] = useState<string | null>(null);

  const load = useCallback(async () => {
    try {
      setFacts(
        await api<MemoryFact[]>(
          `/memory/${encodeURIComponent(userId)}?all_scopes=${allScopes ? "true" : "false"}`,
        ),
      );
      setError(null);
    } catch (err) {
      setError((err as Error).message);
    }
  }, [userId, allScopes]);

  useEffect(() => {
    void load();
  }, [load]);

  async function save() {
    setError(null);
    setFlash(null);
    try {
      await api<MemoryFact>(`/memory/${encodeURIComponent(userId)}`, {
        method: "POST",
        body: JSON.stringify({ key, value, case_id: caseId.trim() || null }),
      });
      setFlash("Fact saved.");
      await load();
    } catch (err) {
      setError((err as Error).message);
    }
  }

  async function clear() {
    setError(null);
    setFlash(null);
    try {
      const result = await api<{ deleted: number }>(`/memory/${encodeURIComponent(userId)}`, {
        method: "DELETE",
      });
      setFlash(`Deleted ${result.deleted} facts.`);
      await load();
    } catch (err) {
      setError((err as Error).message);
    }
  }

  return (
    <Card
      title="Persistent memory"
      subtitle="SQLite is authoritative. Case-scoped facts are never returned to another case."
      actions={
        <button className="btn" onClick={() => void load()}>
          Refresh
        </button>
      }
    >
      <div className="row">
        <Labeled label="User id">
          <input value={userId} onChange={(event) => setUserId(event.target.value)} />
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
      {flash && <Notice tone="success">{flash}</Notice>}

      {facts.length === 0 ? (
        <Empty>No memory for this user.</Empty>
      ) : (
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
                <td>{timestamp(fact.updated_at)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}

      <hr />
      <div className="row">
        <Labeled label="Key">
          <input value={key} onChange={(event) => setKey(event.target.value)} />
        </Labeled>
        <Labeled label="Value">
          <input value={value} onChange={(event) => setValue(event.target.value)} />
        </Labeled>
        <Labeled label="Case id" hint="blank = user scope">
          <input value={caseId} onChange={(event) => setCaseId(event.target.value)} />
        </Labeled>
      </div>
      <div className="row">
        <button className="btn btn-primary" onClick={() => void save()}>
          Save fact
        </button>
        <button className="btn btn-reject" onClick={() => void clear()}>
          Delete all memory for this user
        </button>
      </div>
    </Card>
  );
}
