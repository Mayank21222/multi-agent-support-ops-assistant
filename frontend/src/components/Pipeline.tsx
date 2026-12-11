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
  supervisor: { key: "supervisor", label: "Assistant" },
  billing_worker: { key: "billing", label: "Billing team" },
  technical_worker: { key: "technical", label: "Technical team" },
  support_worker: { key: "support", label: "Support team" },
  validate_result: { key: "final_check", label: "Final check" },
  approval_gate: { key: "approval", label: "Your approval" },
  execute_refund: { key: "action", label: "Refund" },
  cancel_refund: { key: "action", label: "Refund" },
  clarify: { key: "clarify", label: "More info" },
  finalize: { key: "response", label: "Reply" },
  memory_update: { key: "saved", label: "Saved" },
};

function msBetween(from: unknown, to: unknown): number {
  if (typeof from !== "string" || typeof to !== "string") return 0;
  const start = new Date(from).getTime();
  const end = new Date(to).getTime();
  if (Number.isNaN(start) || Number.isNaN(end)) return 0;
  return Math.max(0, end - start);
}

function formatDuration(ms: number): string {
  if (ms < 1000) return "under 1s";
  if (ms < 10_000) return `${(ms / 1000).toFixed(1)}s`;
  return `${Math.round(ms / 1000)}s`;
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

  // The information check happens inside the specialist before any approval,
  // so show it there even though the log has no separate node for it.
  const specialist = stages.findIndex(
    (stage) => stage.key === "billing" || stage.key === "technical",
  );
  if (specialist >= 0) {
    stages.splice(specialist + 1, 0, {
      key: "check",
      label: "Check details",
      ms: 0,
      state: "done",
    });
  }

  // A task created moments ago has no log yet: preview the expected path.
  if (stages.length === 0) {
    const queued: Stage[] = [
      { key: "supervisor", label: "Assistant", ms: 0, state: "queued" },
    ];
    if (task.route === "billing_worker") {
      queued.push({ key: "billing", label: "Billing team", ms: 0, state: "queued" });
    } else if (task.route === "technical_worker") {
      queued.push({ key: "technical", label: "Technical team", ms: 0, state: "queued" });
    }
    queued.push({ key: "response", label: "Reply", ms: 0, state: "queued" });
    return queued;
  }

  const last = stages[stages.length - 1];
  switch (task.status) {
    case "waiting_for_approval": {
      // The gate interrupts before it can write a log entry, so add it here.
      const gate = byKey.get("approval");
      if (gate) gate.state = "waiting";
      else stages.push({ key: "approval", label: "Your approval", ms: 0, state: "waiting" });
      break;
    }
    case "waiting_for_clarification": {
      const clarify = byKey.get("clarify");
      if (clarify) clarify.state = "waiting";
      else stages.push({ key: "clarify", label: "More info", ms: 0, state: "waiting" });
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
    <section className="pipeline" aria-label="How this request was handled">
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
            {stage.ms > 0 && (
              <span className="pipeline-ms" title="Time spent on this step">
                {formatDuration(stage.ms)}
              </span>
            )}
          </li>
        ))}
      </ol>
    </section>
  );
}
