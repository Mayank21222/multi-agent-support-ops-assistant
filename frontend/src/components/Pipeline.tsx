import type { TaskView } from "../types";

type StageState = "done" | "active" | "waiting" | "queued" | "failed";

type Stage = {
  key: string;
  label: string;
  ms: number;
  state: StageState;
};

/**
 * Internal graph nodes folded into the customer-facing workflow:
 * supervisor → specialist → check details → approval → action → response → saved.
 * `validate_input` is an internal guard and is not shown.
 */
const STAGE_FOR: Record<string, { key: string; label: string }> = {
  supervisor: { key: "supervisor", label: "Supervisor" },
  billing_worker: { key: "billing", label: "Billing agent" },
  technical_worker: { key: "technical", label: "Technical agent" },
  validate_result: { key: "check", label: "Check details" },
  approval_gate: { key: "approval", label: "Human approval" },
  execute_refund: { key: "action", label: "Action" },
  cancel_refund: { key: "action", label: "Action" },
  clarify: { key: "clarify", label: "Clarify" },
  finalize: { key: "response", label: "Response" },
  memory_update: { key: "saved", label: "Saved" },
};

function msBetween(from: unknown, to: unknown): number {
  if (typeof from !== "string" || typeof to !== "string") return 0;
  const start = new Date(from).getTime();
  const end = new Date(to).getTime();
  if (Number.isNaN(start) || Number.isNaN(end)) return 0;
  return Math.max(0, end - start);
}

function formatMs(ms: number): string {
  if (ms < 1000) return `${ms} ms`;
  return `${(ms / 1000).toFixed(ms < 10_000 ? 1 : 0)} s`;
}

function buildStages(task: TaskView): Stage[] {
  const entries = task.execution_log;
  const stages: Stage[] = [];
  const byKey = new Map<string, Stage>();

  entries.forEach((entry, index) => {
    const node = typeof entry.node === "string" ? entry.node : "";
    const mapped = STAGE_FOR[node];
    if (!mapped) return;

    let stage = byKey.get(mapped.key);
    if (!stage) {
      stage = { key: mapped.key, label: mapped.label, ms: 0, state: "done" };
      byKey.set(mapped.key, stage);
      stages.push(stage);
    }
    // Attribute the time until the next log entry to this stage.
    stage.ms += msBetween(entry.ts, entries[index + 1]?.ts);
  });

  // A task created moments ago has no log yet: preview the expected path.
  if (stages.length === 0) {
    const queued: Stage[] = [
      { key: "supervisor", label: "Supervisor", ms: 0, state: "queued" },
    ];
    if (task.route === "billing_worker") {
      queued.push({ key: "billing", label: "Billing agent", ms: 0, state: "queued" });
    } else if (task.route === "technical_worker") {
      queued.push({ key: "technical", label: "Technical agent", ms: 0, state: "queued" });
    }
    queued.push({ key: "response", label: "Response", ms: 0, state: "queued" });
    return queued;
  }

  const last = stages[stages.length - 1];
  switch (task.status) {
    case "waiting_for_approval": {
      // The gate interrupts before it can write a log entry, so add it here.
      const gate = byKey.get("approval");
      if (gate) gate.state = "waiting";
      else stages.push({ key: "approval", label: "Human approval", ms: 0, state: "waiting" });
      break;
    }
    case "waiting_for_clarification": {
      const clarify = byKey.get("clarify");
      if (clarify) clarify.state = "waiting";
      else stages.push({ key: "clarify", label: "Clarify", ms: 0, state: "waiting" });
      break;
    }
    case "running":
      last.state = "active";
      break;
    case "failed":
    case "max_steps_exceeded":
      last.state = "failed";
      break;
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
            key={`${stage.key}-${index}`}
            className={`pipeline-stage is-${stage.state}`}
            aria-current={
              stage.state === "active" || stage.state === "waiting" ? "step" : undefined
            }
          >
            <span className="pipeline-dot" aria-hidden />
            <span className="pipeline-label">{stage.label}</span>
            {stage.ms > 0 && <span className="pipeline-ms">+{formatMs(stage.ms)}</span>}
          </li>
        ))}
      </ol>
    </section>
  );
}
