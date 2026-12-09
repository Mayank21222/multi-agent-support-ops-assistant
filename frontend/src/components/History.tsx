import { buildHistory } from "../history";
import type { TaskView } from "../types";
import { relativeTime, timestamp } from "./ui";

/**
 * A short, plain-language record of how a request was handled. The raw
 * execution log is intentionally not rendered: it exposes internal node and
 * tool names, which mean nothing to a reviewer and invited mistrust.
 */
export default function History({ task }: { task: TaskView }) {
  const steps = buildHistory(task);
  if (steps.length === 0) return null;

  return (
    <section className="history" aria-label="What happened">
      <h4>What happened</h4>
      <ol className="history-list">
        {steps.map((step, index) => (
          <li key={`${step.key}-${index}`} className={`history-step is-${step.tone}`}>
            <span className="history-dot" aria-hidden />
            <span className="history-label">{step.label}</span>
            {step.at && (
              <time
                className="history-time muted small"
                dateTime={step.at}
                title={timestamp(step.at)}
              >
                {relativeTime(step.at)}
              </time>
            )}
          </li>
        ))}
      </ol>
    </section>
  );
}
