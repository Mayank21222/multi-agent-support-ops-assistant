import { useState } from "react";
import { api } from "../api";
import type { EvaluationSummary } from "../types";
import { Card, ErrorBanner, Labeled, Notice } from "./ui";

const PROVIDERS = ["rulebased", "ollama", "gemini", "current"] as const;

export default function Evaluation() {
  const [provider, setProvider] = useState<(typeof PROVIDERS)[number]>("rulebased");
  const [limit, setLimit] = useState(0);
  const [busy, setBusy] = useState(false);
  const [summary, setSummary] = useState<EvaluationSummary | null>(null);
  const [error, setError] = useState<string | null>(null);

  async function run() {
    setBusy(true);
    setError(null);
    setSummary(null);
    try {
      const result = await api<EvaluationSummary>("/evaluate", {
        method: "POST",
        body: JSON.stringify({ provider, limit: limit > 0 ? limit : null }),
      });
      setSummary(result);
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setBusy(false);
    }
  }

  return (
    <Card
      title="Evaluation"
      subtitle="41 fixed tasks. Rule-based is a deterministic baseline; Ollama and Gemini are real model runs. Reports record the provider that produced the numbers."
    >
      <div className="row">
        <Labeled label="Provider">
          <select value={provider} onChange={(event) => setProvider(event.target.value as typeof provider)}>
            {PROVIDERS.map((option) => (
              <option key={option} value={option}>
                {option}
              </option>
            ))}
          </select>
        </Labeled>
        <Labeled label="Limit" hint="0 = all tasks">
          <input
            type="number"
            min={0}
            max={200}
            value={limit}
            onChange={(event) => setLimit(Number(event.target.value))}
          />
        </Labeled>
        <button className="btn btn-primary" onClick={() => void run()} disabled={busy}>
          {busy ? "Running…" : "Run evaluation"}
        </button>
      </div>

      <p className="muted small">
        A full Gemini run issues ~41 model calls. On the free tier, pace it with
        <code> GEMINI_MIN_INTERVAL_SECONDS=6 </code> from the CLI instead of the console.
      </p>

      <ErrorBanner message={error} />

      {summary && (
        <>
          <Notice tone="success">
            {summary.dataset_task_count} tasks · provider <code>{summary.provider_used}</code> · LLM run:{" "}
            {summary.is_llm_evaluation ? "yes" : "no"}
          </Notice>
          <pre className="json">{JSON.stringify(summary.metrics, null, 2)}</pre>
          <p className="muted small">
            JSON: <code>{summary.report_paths.json}</code>
            <br />
            Markdown: <code>{summary.report_paths.markdown}</code>
          </p>
        </>
      )}
    </Card>
  );
}
