import type { TaskView } from "../types";

const LABELS: Record<string, string> = {
  validate_input: "Validate",
  supervisor: "Supervisor",
  billing_worker: "Billing",
  technical_worker: "Technical",
  validate_result: "Check result",
  approval_gate: "Approval",
  execute_refund: "Refund",
  cancel_refund: "Cancelled",
  clarify: "Clarify",
  finalize: "Finalize",
  memory_update: "Memory",
};

type StageState = "done" | "active" | "waiting" | "queued" | "failed";

type Stage = {
  node: string;
  label: string;
  ms?: number;
  state: StageState;
};

function stageLabel(node: string): string {
  return (
    LABELS[node] ??
    node.replace(/_/g, " ").replace(/\b\w/g, (character) => character.toUpperCase())
  );
}

function msBetween(from: unknown, to: unknown): number | undefined {
  if (typeof from !== "string" || typeof to !== "string") return undefined;
  const start = new Date(from).getTime();
  const end = new Date(to).getTime();
  if (Number.isNaN(start) || Number.isNaN(end)) return undefined;
  return Math.max(0, end - start);
}

/**
 * Turn the execution log into the pipeline the reviewer actually sees: each
 * node once, in the order it ran, with the time until the next step.
 */
function buildStages(task: TaskView): Stage[] {
  const entries = task.execution_log;
  const stages: Stage[] = [];
  const seen = new Set<string>();

  entries.forEach((entry, index) => {
    const node = typeof entry.node === "string" ? entry.node : "";
    if (!node || seen.has(node)) return;
    seen.add(node);
    stages.push({
      node,
      label: stageLabel(node),
      ms: msBetween(entry.ts, entries[index + 1]?.ts),
      state: "done",
    });
  });

  // A task created moments ago has no log yet: show the expected path instead
  // of an empty strip.
  if (stages.length === 0) {
    const queued = ["validate_input", "supervisor"];
    if (task.route) queued.push(task.route);
    queued.push("finalize");
    return queued.map((node) => ({
      node,
      label: stageLabel(node),
      state: task.status === "running" ? "queued" : "queued",
    }));
  }

  if (task.status === "waiting_for_approval") {
    // The gate interrupts before it can write a log entry, so add it here.
    const gate = stages.find((stage) => stage.node === "approval_gate");
    if (gate) gate.state = "waiting";
    else stages.push({ node: "approval_gate", label: "Approval", state: "waiting" });
  } else if (task.status === "waiting_for_clarification") {
    const clarify = stages.find((stage) => stage.node === "clarify");
    if (clarify) clarify.state = "waiting";
    else stages.push({ node: "clarify", label: "Clarify", state: "waiting" });
  } else if (task.status === "running") {
    stages[stages.length - 1].state = "active";
  } else if (task.status === "failed" || task.status === "max_steps_exceeded") {
    stages[stages.length - 1].state = "failed";
  }

  return stages;
}

export default function Pipeline({ task }: { task: TaskView }) {
  const stages = buildStages(task);
  if (stages.length === 0) return null;

  return (
    <section className="pipeline" aria-label="Workflow pipeline">
      <ol className="pipeline-track">
        {stages.map((stage, index) => (
          <li
            key={`${stage.node}-${index}`}
            className={`pipeline-stage is-${stage.state}`}
            aria-current={
              stage.state === "active" || stage.state === "waiting" ? "step" : undefined
            }
          >
            <span className="pipeline-dot" aria-hidden />
            <span className="pipeline-label">{stage.label}</span>
            {stage.ms !== undefined && <span className="pipeline-ms">+{stage.ms} ms</span>}
          </li>
        ))}
      </ol>
    </section>
  );
}
