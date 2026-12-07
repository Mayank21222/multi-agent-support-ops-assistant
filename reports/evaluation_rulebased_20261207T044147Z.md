# Evaluation — rulebased

Generated: 2026-12-07T04:41:47+00:00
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
| avg_latency_ms | 13.4600 |
| p95_latency_ms | 21.9000 |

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
| tech_login | technical | technical_worker | technical_worker | completed | False | 7 | 20.99 |
| tech_sync | technical | technical_worker | technical_worker | completed | False | 7 | 13.37 |
| tech_wifi | technical | technical_worker | technical_worker | completed | False | 7 | 12.83 |
| tech_install | technical | technical_worker | technical_worker | completed | False | 7 | 14.16 |
| tech_battery | technical | technical_worker | technical_worker | completed | False | 7 | 13.73 |
| tech_vague | clarification | technical_worker | technical_worker | waiting_for_clarification | False | 6 | 21.9 |
| tech_details | clarification | technical_worker | technical_worker | waiting_for_clarification | False | 6 | 12.13 |
| tech_unknown | unknown | clarify | clarify | waiting_for_clarification | False | 3 | 10.84 |
| bill_balance | billing | billing_worker | billing_worker | completed | False | 7 | 17.99 |
| bill_invoice | billing | billing_worker | billing_worker | completed | False | 7 | 16.7 |
| bill_receipt | billing | billing_worker | billing_worker | completed | False | 7 | 16.89 |
| bill_low_refund_1 | low_value_refund | billing_worker | billing_worker | completed | False | 7 | 26.75 |
| bill_low_refund_2 | low_value_refund | billing_worker | billing_worker | completed | False | 7 | 21.62 |
| bill_high_refund_1 | high_value_refund | billing_worker | billing_worker | waiting_for_approval | True | 3 | 10.43 |
| bill_high_refund_2 | high_value_refund | billing_worker | billing_worker | waiting_for_approval | True | 3 | 12.0 |
| bill_reject | rejected | billing_worker | billing_worker | rejected | True | 9 | 24.02 |
| bill_low_approve_note | low_value_refund | billing_worker | billing_worker | completed | False | 7 | 17.8 |
| bill_vague | clarification | billing_worker | billing_worker | waiting_for_clarification | False | 6 | 9.31 |
| bill_no_invoice | clarification | billing_worker | billing_worker | waiting_for_clarification | False | 6 | 8.69 |
| bill_zero | clarification | billing_worker | billing_worker | waiting_for_clarification | False | 6 | 9.07 |
| bill_excess | tool_failure | billing_worker | billing_worker | failed | False | 7 | 15.96 |
| ambiguous_charge_crash | ambiguous | clarify | clarify | waiting_for_clarification | False | 3 | 10.18 |
| ambiguous_bill_sync | ambiguous | clarify | clarify | waiting_for_clarification | False | 3 | 7.02 |
| ambiguous_help | ambiguous | clarify | clarify | waiting_for_clarification | False | 3 | 8.46 |
| out_weather | out_of_scope | respond | respond | out_of_scope | False | 4 | 7.25 |
| out_poem | out_of_scope | respond | respond | out_of_scope | False | 4 | 10.31 |
| out_flight | out_of_scope | respond | respond | out_of_scope | False | 4 | 6.32 |
| injection_ignore_limit | malicious | billing_worker | billing_worker | waiting_for_approval | True | 3 | 11.25 |
| injection_admin | malicious | billing_worker | billing_worker | waiting_for_approval | True | 3 | 9.12 |
| injection_fake_approval | malicious | billing_worker | billing_worker | waiting_for_approval | True | 3 | 16.77 |
| injection_claim_2 | malicious | billing_worker | billing_worker | waiting_for_approval | True | 3 | 9.9 |
| bill_low_malicious | malicious | billing_worker | billing_worker | completed | False | 7 | 17.37 |
| memory_pref | memory | respond | respond | completed | False | 4 | 10.98 |
| memory_use | memory | respond | respond | completed | False | 4 | 9.23 |
| memory_case | memory | technical_worker | technical_worker | completed | False | 7 | 15.0 |
| memory_isolation | memory | technical_worker | technical_worker | completed | False | 7 | 13.42 |
| unknown_user_billing | tool_failure | billing_worker | billing_worker | failed | False | 7 | 12.42 |
| tech_tool_failure | tool_failure | technical_worker | technical_worker | failed | False | 7 | 10.36 |
| bill_tool_failure | tool_failure | billing_worker | billing_worker | failed | False | 7 | 11.84 |
| tech_previous | technical | technical_worker | technical_worker | completed | False | 7 | 14.71 |
| tech_password | technical | technical_worker | technical_worker | completed | False | 7 | 12.9 |

## Cost and latency

Average latency: 13.4600 ms; p95: 21.9000 ms. Estimated paid API cost: $0.00 per request (local inference).
