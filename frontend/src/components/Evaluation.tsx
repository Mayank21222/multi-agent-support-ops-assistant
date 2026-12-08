import { useEffect, useMemo, useState } from "react";
import { api } from "../api";
import type { EvaluationSummary } from "../types";
import { useToast } from "../hooks/useToast";
import { Card, Empty, ErrorBanner, Notice, Select, Spinner, relativeTime } from "./ui";

const SERVERLESS_LIMIT = 5;

/** Scopes the console can ask for; the API caps serverless runs at 5 tasks. */
const LIMIT_OPTIONS = [
  { value: 5, label: "Sample · 5 tasks" },
  { value: 10, label: "10 tasks" },
  { value: 20, label: "20 tasks" },
  { value: 41, label: "Full suite · 41 tasks" },
];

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
  // Memoised so the fallback array keeps a stable identity; otherwise the
  // effect below re-runs on every render.
  const available = useMemo(
    () => (providers.length > 0 ? providers : ["rulebased"]),
    [providers],
  );
  const [provider, setProvider] = useState("rulebased");
  const [limit, setLimit] = useState(SERVERLESS_LIMIT);
  const [busy, setBusy] = useState(false);
  const [summary, setSummary] = useState<EvaluationSummary | null>(null);
  const [ranAt, setRanAt] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [showRaw, setShowRaw] = useState(false);
  const toast = useToast();

  useEffect(() => {
    if (!available.includes(provider)) setProvider(available[0]);
  }, [available, provider]);

  const providerOptions = useMemo(
    () =>
      available.map((value) => ({
        value,
        label: (PROVIDER_LABELS[value] ?? { label: value }).label,
      })),
    [available],
  );
  const providerNote = (PROVIDER_LABELS[provider] ?? { note: "" }).note;

  // A hosted deployment only offers the 5-task sample; never send a scope the
  // API will refuse.
  const scopeOptions = serverless ? [LIMIT_OPTIONS[0]] : LIMIT_OPTIONS;
  const scope = scopeOptions.some((option) => option.value === limit)
    ? limit
    : scopeOptions[0].value;

  async function run() {
    setBusy(true);
    setError(null);
    setSummary(null);
    try {
      const result = await api<EvaluationSummary>("/evaluate", {
        method: "POST",
        body: JSON.stringify({ provider, limit: scope }),
      });
      setSummary(result);
      setRanAt(new Date().toISOString());
      toast.push(
        `${result.dataset_task_count} tasks measured with ${PROVIDER_LABELS[result.provider_used]?.label ?? result.provider_used}`,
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
      title="Evaluation"
      subtitle="The same fixed suite and scoring, for whichever provider can run here."
    >
      {serverless && (
        <Notice tone="warn">
          <strong>Hosted demo:</strong> a run is capped at {SERVERLESS_LIMIT} tasks to fit the
          request timeout. Full numbers come from the repository runner.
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
            options={providerOptions}
            onChange={setProvider}
            ariaLabel="Evaluation provider"
          />
        </div>
        <div className="field">
          <span className="field-label">
            Scope
            <span className="hint">
              {serverless ? "hosted demo limit" : "same tasks for every provider"}
            </span>
          </span>
          <Select
            value={scope}
            options={scopeOptions}
            onChange={setLimit}
            ariaLabel="Evaluation scope"
          />
        </div>
        <button className="btn btn-primary" onClick={() => void run()} disabled={busy}>
          {busy ? <Spinner label="Running…" /> : "Run evaluation"}
        </button>
      </div>

      <ErrorBanner message={error} />

      {!summary && !busy && (
        <Empty>No run yet in this session. Pick a provider and run the suite.</Empty>
      )}

      {summary && (
        <>
          <Notice tone="success">
            <strong>{summary.dataset_task_count} tasks</strong> ·{" "}
            {PROVIDER_LABELS[summary.provider_used]?.label ?? summary.provider_used} ·{" "}
            {summary.is_llm_evaluation ? "model run" : "deterministic baseline"}
            {ranAt && <> · ran {relativeTime(ranAt)}</>}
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
          </div>
          {showRaw && <pre className="json">{JSON.stringify(summary.metrics, null, 2)}</pre>}
        </>
      )}
    </Card>
  );
}
