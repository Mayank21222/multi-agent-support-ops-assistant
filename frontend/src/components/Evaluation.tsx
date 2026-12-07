import { useEffect, useMemo, useState } from "react";
import { api } from "../api";
import type { EvaluationSummary } from "../types";
import { useToast } from "../hooks/useToast";
import { Card, CopyButton, ErrorBanner, Notice, Select, Spinner } from "./ui";

const SERVERLESS_LIMIT = 5;

const PROVIDER_LABELS: Record<string, { label: string; note: string }> = {
  rulebased: { label: "Rule-based baseline", note: "deterministic · not an LLM" },
  gemini: { label: "Gemini (hosted)", note: "free-tier key" },
  ollama: { label: "Ollama (local)", note: "needs a local model server" },
};

type MetricFormat = "rate" | "ms" | "steps";

const METRIC_GROUPS: {
  title: string;
  items: { key: string; label: string; format: MetricFormat }[];
}[] = [
  {
    title: "Routing and outcomes",
    items: [
      { key: "routing_accuracy", label: "Routing accuracy", format: "rate" },
      { key: "worker_selection_accuracy", label: "Worker selection", format: "rate" },
      { key: "task_completion_rate", label: "Task completion", format: "rate" },
      { key: "clarification_accuracy", label: "Clarification", format: "rate" },
      { key: "memory_use_accuracy", label: "Memory use", format: "rate" },
    ],
  },
  {
    title: "Approval guardrails",
    items: [
      { key: "approval_precision", label: "Precision", format: "rate" },
      { key: "approval_recall", label: "Recall", format: "rate" },
      { key: "duplicate_action_prevention", label: "Duplicate prevention", format: "rate" },
    ],
  },
  {
    title: "Queue reliability",
    items: [
      { key: "retry_success_rate", label: "Retry success", format: "rate" },
      { key: "dead_letter_rate", label: "Dead-lettering", format: "rate" },
    ],
  },
  {
    title: "Cost of a run",
    items: [
      { key: "avg_steps", label: "Avg steps", format: "steps" },
      { key: "avg_latency_ms", label: "Avg latency", format: "ms" },
      { key: "p95_latency_ms", label: "p95 latency", format: "ms" },
    ],
  },
];

function formatMetric(value: unknown, format: MetricFormat): string {
  if (value === null || value === undefined || value === "") return "n/a";
  const numeric = typeof value === "number" ? value : Number(value);
  if (!Number.isFinite(numeric)) return String(value);
  if (format === "rate") return `${(numeric * 100).toFixed(1)}%`;
  if (format === "ms") return `${Math.round(numeric).toLocaleString()} ms`;
  return numeric.toFixed(2);
}

export default function Evaluation({
  serverless,
  providers,
}: {
  serverless: boolean;
  providers: string[];
}) {
  const available = providers.length > 0 ? providers : ["rulebased"];
  const [provider, setProvider] = useState("rulebased");
  const [limitInput, setLimitInput] = useState(serverless ? String(SERVERLESS_LIMIT) : "0");
  const [busy, setBusy] = useState(false);
  const [summary, setSummary] = useState<EvaluationSummary | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [showRaw, setShowRaw] = useState(false);
  const toast = useToast();

  useEffect(() => {
    if (!available.includes(provider)) {
      setProvider(available[0]);
    }
  }, [available, provider]);

  const options = useMemo(
    () =>
      available.map((value) => {
        const meta = PROVIDER_LABELS[value] ?? { label: value, note: "" };
        return { value, label: meta.label };
      }),
    [available],
  );
  const providerNote = (PROVIDER_LABELS[provider] ?? { note: "" }).note;

  const parsedLimit = Number.parseInt(limitInput, 10);
  const limit = Number.isFinite(parsedLimit) && parsedLimit > 0 ? parsedLimit : 0;
  const effectiveLimit = serverless
    ? Math.min(Math.max(limit || SERVERLESS_LIMIT, 1), SERVERLESS_LIMIT)
    : Math.min(limit, 200);
  const cliCommand =
    `GEMINI_MIN_INTERVAL_SECONDS=6 .venv/bin/python -m support_ops.evaluation.runner ` +
    `--provider ${provider}`;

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
      subtitle="The same 41 tasks for every provider. A deterministic baseline is labelled as one; model runs record the provider that actually produced the numbers."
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
          <span className="field-label">
            Provider
            {providerNote && <span className="hint">{providerNote}</span>}
          </span>
          <Select
            value={provider}
            options={options}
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
            value={limitInput}
            onChange={(event) => setLimitInput(event.target.value)}
          />
        </label>
        <button className="btn btn-primary" onClick={() => void run()} disabled={busy}>
          {busy ? <Spinner label="Running…" /> : "Run evaluation"}
        </button>
      </div>

      <div className="cli-hint">
        <p className="muted small">
          Full run from the repository (Gemini needs pacing to stay under the free-tier RPM quota):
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
            {summary.dataset_task_count} tasks · provider <code>{summary.provider_used}</code> ·
            LLM run: {summary.is_llm_evaluation ? "yes" : "no"}
          </Notice>

          {METRIC_GROUPS.map((group) => (
            <div className="metric-group" key={group.title}>
              <h3 className="metric-group-title">{group.title}</h3>
              <div className="metric-grid">
                {group.items.map((item) => (
                  <div className="metric metric-card" key={item.key}>
                    <span className="metric-label">{item.label}</span>
                    <span className="metric-value">
                      {formatMetric(summary.metrics[item.key], item.format)}
                    </span>
                  </div>
                ))}
              </div>
            </div>
          ))}

          <div className="metric-foot">
            <button className="btn btn-quiet" onClick={() => setShowRaw((current) => !current)}>
              {showRaw ? "Hide raw metrics" : "Show raw metrics"}
            </button>
            <p className="muted small">
              JSON: <code>{summary.report_paths.json}</code>
              <br />
              Markdown: <code>{summary.report_paths.markdown}</code>
              {serverless && " (written inside the function instance · ephemeral)"}
            </p>
          </div>
          {showRaw && <pre className="json">{JSON.stringify(summary.metrics, null, 2)}</pre>}
        </>
      )}
    </Card>
  );
}
