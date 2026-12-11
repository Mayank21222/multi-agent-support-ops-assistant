// The task detail used to render the raw execution log, which exposed internal
// node names, tool names and timings. That log is still recorded by the backend
// for auditing, but the console turns it into a short, plain-language history
// instead: what happened, in order, with no model or tool jargon.

import type { LogEntry, TaskView } from "./types";

export type HistoryTone = "neutral" | "good" | "warn" | "bad";

export interface HistoryStep {
  key: string;
  label: string;
  at: string;
  tone: HistoryTone;
}

function text(value: unknown): string {
  return typeof value === "string" ? value : "";
}

function rupees(value: unknown): string | null {
  if (typeof value !== "number" || !Number.isFinite(value)) return null;
  return `₹${value.toLocaleString("en-IN", { maximumFractionDigits: 2 })}`;
}

const ROUTE_LABELS: Record<string, string> = {
  billing_worker: "Sent to the billing team",
  technical_worker: "Sent to the technical team",
  clarify: "Asked the customer for more detail",
  respond: "Answered directly",
};

const TOOL_LABELS: Record<string, string> = {
  lookup_customer: "Found the customer's account",
  check_billing: "Reviewed the invoices and balance",
  troubleshoot: "Searched the help articles",
  execute_refund: "Sent the refund",
};

function stepFor(entry: LogEntry): HistoryStep | null {
  const node = text(entry.node);
  const event = text(entry.event);
  const data = (entry.data ?? {}) as Record<string, unknown>;
  const at = text(entry.ts);
  const make = (label: string, tone: HistoryTone = "neutral"): HistoryStep => ({
    key: `${node}:${event}:${at}`,
    label,
    at,
    tone,
  });

  if (node === "validate_input" && event === "input_validated") {
    return make("Message received and checked");
  }

  if (node === "supervisor" && event === "routing_decision") {
    const label = ROUTE_LABELS[text(data.action)];
    return label ? make(label) : null;
  }

  if (node === "support_worker" && event === "worker_completed") {
    const source = text(data.source);
    return make(
      source ? `Support answered from ${source}` : "The support team answered",
      "good",
    );
  }

  if (
    (node === "supervisor" && event === "clarification_requested") ||
    (node === "clarify" && event === "clarification_sent")
  ) {
    return make("Asked the customer for more detail", "warn");
  }

  if (node === "billing_worker" && event === "approval_requested") {
    const amount = rupees(data.amount_inr);
    return make(
      amount ? `Waiting for your approval on a ${amount} refund` : "Waiting for your approval",
      "warn",
    );
  }

  if (node === "approval_gate" && event === "approval_resumed") {
    return data.approved === false
      ? make("Your reviewer declined the refund — nothing was sent", "bad")
      : make("You approved the refund", "good");
  }

  if (node === "cancel_refund" && event === "refund_cancelled") {
    return make("Refund declined — nothing was sent", "bad");
  }

  if (node === "finalize" && event === "final_response_ready") {
    return make("Reply sent to the customer", "good");
  }

  if (node === "memory_update" && event === "memory_updated") {
    return make("Saved the outcome for next time");
  }

  if (node === "supervisor" && event === "max_steps_reached") {
    return make("Stopped at the safety limit before completing", "bad");
  }

  if (node === "supervisor" && event === "clarification_limit_reached") {
    return make("Stopped because more detail was still needed", "bad");
  }

  if (event === "tool_call") {
    const tool = text(data.tool);
    const ok = data.ok !== false;
    if (tool === "prepare_refund") {
      const amount = rupees(data.amount_inr);
      return make(
        ok
          ? amount
            ? `Prepared a ${amount} refund for review`
            : "Prepared the refund for review"
          : "The refund could not be prepared",
        ok ? "neutral" : "bad",
      );
    }
    if (tool === "execute_refund") {
      return make(ok ? "Refund sent" : "The refund could not be sent", ok ? "good" : "bad");
    }
    if (tool === "lookup_customer" && !ok) {
      return make("Could not find the customer's account", "bad");
    }
    const label = TOOL_LABELS[tool];
    return label ? make(label) : null;
  }

  if (
    event === "invalid_intent" ||
    event === "invalid_worker_output" ||
    event === "result_invalid"
  ) {
    return make("Handled safely", "warn");
  }

  return null;
}

/**
 * Turn the audit log into an ordered, customer-safe history. Consecutive
 * duplicate labels are collapsed, and a long wait is given an explicit last
 * step so the list never ends mid-sentence.
 */
export function buildHistory(task: TaskView): HistoryStep[] {
  const steps: HistoryStep[] = [];
  for (const entry of task.execution_log ?? []) {
    const step = stepFor(entry);
    if (!step) continue;
    const previous = steps[steps.length - 1];
    if (previous && previous.label === step.label) continue;
    steps.push(step);
  }

  const labels = new Set(steps.map((step) => step.label));
  if (
    task.status === "waiting_for_approval" &&
    ![...labels].some((label) => label.startsWith("Waiting for your approval"))
  ) {
    steps.push({
      key: "waiting:approval",
      label: "Waiting for your approval",
      at: task.updated_at,
      tone: "warn",
    });
  }
  if (
    task.status === "waiting_for_clarification" &&
    ![...labels].some((label) => label.startsWith("Asked the customer"))
  ) {
    steps.push({
      key: "waiting:clarification",
      label: "Asked the customer for more detail",
      at: task.updated_at,
      tone: "warn",
    });
  }

  return steps;
}
