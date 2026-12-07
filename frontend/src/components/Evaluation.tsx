import { useEffect, useState } from "react";
import { api } from "../api";
import type { EvaluationSummary } from "../types";
import { useToast } from "../hooks/useToast";
import { Card, CopyButton, ErrorBanner, Notice, Select, Spinner } from "./ui";

const PROVIDERS = ["rulebased", "ollama", "gemini", "current"] as const;

const PROVIDER_OPTIONS = [
  { value: "rulebased", label: "Rule-based (baseline)" },
  { value: "ollama", label: "Ollama (local model)" },
  { value: "gemini", label: "Gemini (hosted)" },
  { value: "current", label: "Current provider" },
] as const;
const SERVERLESS_LIMIT = 5;

export default function Evaluation({ serverless }: { serverless: boolean }) {
  const [provider, setProvider] = useState<(typeof PROVIDERS)[number]>("rulebased");
  const [limit, setLimit] = useState(serverless ? 3 : 0);
  const [busy, setBusy] = useState(false);
  const [summary, setSummary] = useState<EvaluationSummary | null>(null);
  const [error, setError] = useState<string | null>(null);
  const toast = useToast();

  // Health arrives after the first render, so the serverless cap is applied late.
  useEffect(() => {
    if (serverless && (limit === 0 || limit > SERVERLESS_LIMIT)) {
      setLimit(SERVERLESS_LIMIT);
    }
  }, [serverless, limit]);

  const effectiveLimit = serverless ? Math.min(limit || SERVERLESS_LIMIT, SERVERLESS_LIMIT) : limit;
  const cliCommand = `GEMINI_MIN_INTERVAL_SECONDS=6 .venv/bin/python -m support_ops.evaluation.runner --provider ${provider === "current" ? "gemini" : provider}`;

  async function run() {
    setBusy(true);
    setError(null);
    setSummary(null);
    try {
      const result = await api<EvaluationSummary>("/evaluate", {
        method: "POST",
        body: JSON.stringify({ provider, limit: effectiveLimit > 0 ? effectiveLimit : null }),
      });
      setSummary(result);
      toast.push(
        `${result.dataset_task_count} tasks · provider ${result.provider_used}`,
        "success",
      );
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setBusy(false);
    }
  }

  return (
    <Card
      title="Run the fixed suite"
      subtitle="41 fixed tasks. Rule-based is a deterministic baseline; Ollama and Gemini are real model runs. Reports record the provider that produced the numbers."
    >
      {serverless && (
        <Notice tone="warn">
          <strong>This deployment is serverless.</strong> A request cannot run the full 41-task
          suite within the platform's function timeout, so the run is capped at {SERVERLESS_LIMIT}{" "}
          tasks (and the API refuses larger limits). For real numbers, run the suite from the CLI
          and commit the generated report.
        </Notice>
      )}

      <div className="row">
        <div className="field">
          <span className="field-label">Provider</span>
          <Select
            value={provider}
            options={PROVIDER_OPTIONS}
            onChange={setProvider}
            ariaLabel="Evaluation provider"
          />
        </div>
        <label className="field">
          <span className="field-label">
            Limit
            <span className="hint">{serverless ? `max ${SERVERLESS_LIMIT}` : "0 = all 41 tasks"}</span>
          </span>
          <input
            type="number"
            min={0}
            max={serverless ? SERVERLESS_LIMIT : 200}
            value={limit}
            onChange={(event) => setLimit(Number(event.target.value))}
          />
        </label>
        <button className="btn btn-primary" onClick={() => void run()} disabled={busy}>
          {busy ? <Spinner label="Running…" /> : "Run evaluation"}
        </button>
      </div>

      <div className="cli-hint">
        <p className="muted small">
          Full run from the repository (free-tier Gemini needs pacing to stay under the RPM quota):
        </p>
        <pre className="command">
          {cliCommand}
          <CopyButton value={cliCommand} label="Copy command" />
        </pre>
      </div>

      <ErrorBanner message={error} />

      {summary && (
        <>
          <Notice tone="success">
            {summary.dataset_task_count} tasks · provider <code>{summary.provider_used}</code> · LLM
            run: {summary.is_llm_evaluation ? "yes" : "no"}
          </Notice>
          <pre className="json">{JSON.stringify(summary.metrics, null, 2)}</pre>
          <p className="muted small">
            JSON: <code>{summary.report_paths.json}</code>
            <br />
            Markdown: <code>{summary.report_paths.markdown}</code>
            {serverless && " (written inside the function instance · ephemeral)"}
          </p>
        </>
      )}
    </Card>
  );
}
