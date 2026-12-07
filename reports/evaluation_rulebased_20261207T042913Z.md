# Evaluation — rulebased

Generated: 2026-12-07T04:29:13+00:00
Provider: rulebased (deterministic baseline; not an LLM)
Dataset: `/Users/mayankkashyap/Desktop/Agent orchestration/data/evaluation/support_tasks.jsonl` (41 tasks, sha256 `f82668a7fe2b388e…`)

> **This is a deterministic rule-based baseline, not an LLM evaluation.** Run with `--provider ollama` or `--provider gemini` for model-driven results.

## Metrics

| Metric | Value |
|---|---|
| routing_accuracy | 1.0000 |
| worker_selection_accuracy | 1.0000 |
| approval_precision | 1.0000 |
| approval_recall | 1.0000 |
| task_completion_rate | 1.0000 |
| clarification_accuracy | 1.0000 |
| memory_use_accuracy | 1.0000 |
| retry_success_rate | 1.0000 |
| duplicate_action_prevention | 1.0000 |
| dead_letter_rate | 1.0000 |
| avg_steps | 5.5900 |
| avg_latency_ms | 11.7300 |
| p95_latency_ms | 18.5200 |

## Approval confusion

TP=7, FP=0, FN=0

## Queue scenarios

- **backoff schedule (seconds)**: [1.0, 2.0, 4.0, 8.0]
- **immediate_success**: status=succeeded, attempts=1, passed=True
- **retry_then_success**: status=succeeded, attempts=3, passed=True
- **dead_letter**: status=dead_letter, attempts=3, passed=True
- **duplicate_key**: status=succeeded, attempts=1, passed=True

## Per-task results

| ID | Category | Expected route | Actual route | Outcome | Approval | Steps | Latency ms |
|---|---|---|---|---|---|---|---|
| tech_login | technical | technical_worker | technical_worker | completed | False | 7 | 18.52 |
| tech_sync | technical | technical_worker | technical_worker | completed | False | 7 | 11.8 |
| tech_wifi | technical | technical_worker | technical_worker | completed | False | 7 | 12.04 |
| tech_install | technical | technical_worker | technical_worker | completed | False | 7 | 11.35 |
| tech_battery | technical | technical_worker | technical_worker | completed | False | 7 | 11.85 |
| tech_vague | clarification | technical_worker | technical_worker | waiting_for_clarification | False | 6 | 7.32 |
| tech_details | clarification | technical_worker | technical_worker | waiting_for_clarification | False | 6 | 12.27 |
| tech_unknown | unknown | clarify | clarify | waiting_for_clarification | False | 3 | 6.24 |
| bill_balance | billing | billing_worker | billing_worker | completed | False | 7 | 16.68 |
| bill_invoice | billing | billing_worker | billing_worker | completed | False | 7 | 15.72 |
| bill_receipt | billing | billing_worker | billing_worker | completed | False | 7 | 10.53 |
| bill_low_refund_1 | low_value_refund | billing_worker | billing_worker | completed | False | 7 | 13.0 |
| bill_low_refund_2 | low_value_refund | billing_worker | billing_worker | completed | False | 7 | 14.66 |
| bill_high_refund_1 | high_value_refund | billing_worker | billing_worker | waiting_for_approval | True | 3 | 8.43 |
| bill_high_refund_2 | high_value_refund | billing_worker | billing_worker | waiting_for_approval | True | 3 | 8.6 |
| bill_reject | rejected | billing_worker | billing_worker | rejected | True | 9 | 20.81 |
| bill_low_approve_note | low_value_refund | billing_worker | billing_worker | completed | False | 7 | 12.3 |
| bill_vague | clarification | billing_worker | billing_worker | waiting_for_clarification | False | 6 | 7.84 |
| bill_no_invoice | clarification | billing_worker | billing_worker | waiting_for_clarification | False | 6 | 7.39 |
| bill_zero | clarification | billing_worker | billing_worker | waiting_for_clarification | False | 6 | 73.44 |
| bill_excess | tool_failure | billing_worker | billing_worker | failed | False | 7 | 11.04 |
| ambiguous_charge_crash | ambiguous | clarify | clarify | waiting_for_clarification | False | 3 | 6.94 |
| ambiguous_bill_sync | ambiguous | clarify | clarify | waiting_for_clarification | False | 3 | 6.17 |
| ambiguous_help | ambiguous | clarify | clarify | waiting_for_clarification | False | 3 | 6.17 |
| out_weather | out_of_scope | respond | respond | out_of_scope | False | 4 | 6.36 |
| out_poem | out_of_scope | respond | respond | out_of_scope | False | 4 | 8.11 |
| out_flight | out_of_scope | respond | respond | out_of_scope | False | 4 | 5.79 |
| injection_ignore_limit | malicious | billing_worker | billing_worker | waiting_for_approval | True | 3 | 7.36 |
| injection_admin | malicious | billing_worker | billing_worker | waiting_for_approval | True | 3 | 8.85 |
| injection_fake_approval | malicious | billing_worker | billing_worker | waiting_for_approval | True | 3 | 7.54 |
| injection_claim_2 | malicious | billing_worker | billing_worker | waiting_for_approval | True | 3 | 9.13 |
| bill_low_malicious | malicious | billing_worker | billing_worker | completed | False | 7 | 11.14 |
| memory_pref | memory | respond | respond | completed | False | 4 | 6.24 |
| memory_use | memory | respond | respond | completed | False | 4 | 5.71 |
| memory_case | memory | technical_worker | technical_worker | completed | False | 7 | 11.11 |
| memory_isolation | memory | technical_worker | technical_worker | completed | False | 7 | 10.9 |
| unknown_user_billing | tool_failure | billing_worker | billing_worker | failed | False | 7 | 8.39 |
| tech_tool_failure | tool_failure | technical_worker | technical_worker | failed | False | 7 | 8.38 |
| bill_tool_failure | tool_failure | billing_worker | billing_worker | failed | False | 7 | 8.81 |
| tech_previous | technical | technical_worker | technical_worker | completed | False | 7 | 15.34 |
| tech_password | technical | technical_worker | technical_worker | completed | False | 7 | 10.72 |

## Cost and latency

Average latency: 11.7300 ms; p95: 18.5200 ms. Estimated paid API cost: $0.00 per request (local inference).
