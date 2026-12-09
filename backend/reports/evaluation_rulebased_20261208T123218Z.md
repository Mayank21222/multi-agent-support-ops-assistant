# Evaluation — rulebased

Generated: 2026-12-08T12:32:18+00:00
Provider: rulebased (deterministic baseline; not an LLM)
Dataset: `data/evaluation/support_tasks.jsonl` (3 tasks, sha256 `f82668a7fe2b388e…`)

> **This is a deterministic rule-based baseline, not an LLM evaluation.** Run with `--provider ollama` or `--provider gemini` for model-driven results.

## Metrics

| Metric | Value |
|---|---|
| routing_accuracy | 1.0000 |
| worker_selection_accuracy | 1.0000 |
| approval_precision | n/a |
| approval_recall | n/a |
| task_completion_rate | 1.0000 |
| clarification_accuracy | n/a |
| memory_use_accuracy | n/a |
| retry_success_rate | 1.0000 |
| duplicate_action_prevention | 1.0000 |
| dead_letter_rate | 1.0000 |
| avg_steps | 7 |
| avg_latency_ms | 13.1800 |
| p95_latency_ms | 13.8800 |

## Approval confusion

TP=0, FP=0, FN=0

## Queue scenarios

- **backoff schedule (seconds)**: [1.0, 2.0, 4.0, 8.0]
- **immediate_success**: status=succeeded, attempts=1, passed=True
- **retry_then_success**: status=succeeded, attempts=3, passed=True
- **dead_letter**: status=dead_letter, attempts=3, passed=True
- **duplicate_key**: status=succeeded, attempts=1, passed=True

## Per-task results

| ID | Category | Expected route | Actual route | Outcome | Approval | Steps | Latency ms |
|---|---|---|---|---|---|---|---|
| tech_login | technical | technical_worker | technical_worker | completed | False | 7 | 13.67 |
| tech_sync | technical | technical_worker | technical_worker | completed | False | 7 | 12.0 |
| tech_wifi | technical | technical_worker | technical_worker | completed | False | 7 | 13.88 |

## Cost and latency

Average latency: 13.1800 ms; p95: 13.8800 ms. Estimated paid API cost: $0.00 per request (local or free-tier hosted inference).

Provider usage: {"calls": 0, "completion_tokens": 0, "prompt_tokens": 0}
