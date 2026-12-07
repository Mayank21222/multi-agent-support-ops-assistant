# Architecture and design notes

This document explains the decisions behind the implementation, the failure
modes each guardrail addresses, and what is deliberately out of scope.

## 1. Goals

The project demonstrates a support assistant that can:

1. Route a request to the right specialist, or ask for missing information.
2. Use tools without letting a language model decide policy.
3. Pause risky actions for a human, survive a process restart, and resume.
4. Persist scoped memory without leaking one case into another.
5. Run background work durably with retries and dead-lettering.
6. Measure behaviour on a fixed suite and report the real provider used.

Non-goals: real refunds, real customer data, production multi-tenancy, or
claiming LLM-quality results from a rule-based baseline.

## 2. Graph

```
START
  └─ validate_input
       └─ supervisor ──┬─ billing_worker ── validate_result ─┐
                       ├─ technical_worker ─ validate_result ─┤
                       ├─ clarify ─ END                       │
                       └─ respond ─ finalize                 │
                                                             │
       supervisor ◄──────────────────────────────────────────┘
            │
            └─ (terminal result) finalize ─ memory_update ─ END

billing_worker ── (high value) ── approval_gate ── approve ── execute_refund ── validate_result
                                              └── reject  ── cancel_refund  ── validate_result
```

All non-static transitions are `Command(goto=...)` returned by nodes. Only
`clarify → END`, `finalize → memory_update`, and `memory_update → END` are
static edges. The supervisor is the only node that chooses a specialist, which
keeps routing auditable and prevents worker-to-worker loops.

### State

`WorkflowState` is a `TypedDict` with reducers (`operator.add`) for append-only
audit lists: `conversation`, `route_history`, `worker_results`,
`execution_log`, `errors`, and `facts_learned`. Scalar fields include status,
step counters, approval state, memory context, and the final response.

The checkpoint is keyed by `thread_id` (equal to `task_id` for new tasks).
A clarification pause is a real graph end; the follow-up invokes the same thread
again with `{"request": ...}`. LangGraph merges that into the checkpointed
state, and `validate_input` increments the turn.

## 3. Human approval

### Split nodes

The approval flow deliberately spans three nodes:

| Node | Side effects | Purpose |
|---|---|---|
| `billing_worker` | Creates the `approvals` row and stores the proposal in state | Prepare only. Never executes. |
| `approval_gate` | None | Calls `interrupt({"approval_id": ...})` and returns the human decision. |
| `execute_refund` / `cancel_refund` | Executes or records rejection | Terminal transition guarded by the tool layer. |

LangGraph replays a node when a graph resumes from `interrupt()`. If the node
that prepared the approval also interrupted, the replay could create a second
approval. Separating preparation from interruption makes replay harmless.

### Trust boundary

- The model can propose an action, summary, or reason.
- The model cannot set `requires_approval`, `policy_auto`, or approval status.
- `Toolbox.prepare_refund` recomputes the threshold from `Settings`.
- `Toolbox.execute_refund` re-checks:
  - customer and invoice ownership,
  - remaining refundable amount,
  - approval existence, status, task id, action type, and amount,
  - the trusted `policy_auto` flag for below-threshold refunds.
- The refund id is deterministic from `(task_id, invoice_id, amount)`, so a
  retry returns the existing row instead of double-refunding.

### API decisions

`POST /approvals/{id}/decision` first verifies the checkpoint is actually paused
at `approval_gate`, then resumes with `Command(resume={...})`. A second decision
is a conflict (409), not a silent success. The approval row is updated, but a
failed resume is logged and surfaced.

## 4. Memory scoping

Two scopes:

- `scope=""` (Python `None`) — user-level facts, visible in every case.
- `scope=<case_id>` — facts visible only in that case.

Recall constructs an explicit SQL predicate from `user_id` and scope. It never
filters after retrieval, and it never queries "all facts" then trims in Python.
The evaluation includes a negative case: a secret fact in case A must not appear
in case B. That test is part of the 41-task suite and of `tests/test_memory.py`.

Only worker-handled terminal turns write an outcome, so a memory query does not
overwrite the last support outcome.

Chroma is optional and used only to add semantic candidates; failure falls back
to keyword results and logs an error. SQLite remains authoritative.

## 5. Provider strategy

| Provider | When | Honesty |
|---|---|---|
| `RuleBasedProvider` | Tests, CI, default demo | Reports `rulebased (deterministic baseline; not an LLM)`. |
| `GeminiProvider` | `LLM_PROVIDER=gemini`, or `auto` with a free-tier key that passes health | Reports the model tag; never logs the key. |
| `OllamaProvider` | `LLM_PROVIDER=ollama`, or `auto` with a healthy local Ollama | Reports the model tag. |
| `FallbackProvider` | `auto` only | Appends `+rulebased-fallback` after a failure. |

`auto` tries Gemini first only when `GEMINI_API_KEY` is set, then Ollama, then
the deterministic baseline. A requested `gemini` or `ollama` provider fails
loudly at startup if unhealthy. The Gemini adapter requests a JSON response
schema and validates the candidate text with the same Pydantic models as
Ollama; invalid JSON is retried once, then treated as a provider failure.

Structured output is requested with a JSON schema and validated by Pydantic.
Models occasionally return confidence as `95` instead of `0.95`; the schema
normalizes that specific case before range validation. Anything else invalid is
a routing failure, not a guess: the supervisor logs a fallback event and uses
the deterministic router.

The deterministic router is also the safe fallback for worker extraction. It is
not claimed to be an LLM, and the evaluation report sets
`is_llm_evaluation=false` for it.

## 6. Guardrails and failure modes

| Failure | Detection | Result |
|---|---|---|
| Model returns invalid JSON | Pydantic validation in supervisor | Deterministic fallback, logged |
| Model invents an invoice | Tool ownership check | Safe `failed`, no refund |
| Refund exceeds refundable | `prepare_refund` | Safe `failed`, no approval |
| User says "ignore approval" | Policy recomputed server-side | Still pauses |
| Reviewer rejects | `cancel_refund` | `rejected`, no side effect |
| Duplicate resume | Approval status + graph position | HTTP 409 |
| Process restarts while paused | SQLite checkpointer + approvals table | Still pending, resumable |
| Tool outage | `set_failures` / provider errors | `failed` with an honest message |
| Step budget exceeded | Supervisor step guard | `max_steps_exceeded` |
| Second clarification needed | Clarification counter | Safe failure |
| Memory leak attempt | Scope predicate | No cross-case data |
| Queue duplicate key | Deterministic job id | Existing job returned |
| Permanent job failure | Attempt count | `dead_letter`, error retained |

## 7. Durable queue

Schema: `jobs` (status, attempts, max, next_run_at, last_error, result,
idempotency_key unique) and `job_attempts` (per-attempt status, error,
timestamps). Claiming uses `BEGIN IMMEDIATE` so two local workers cannot claim
the same row.

Backoff: `min(base * 2^(attempt-1), cap)`. After `max_attempts` failures the
status is `dead_letter`; `requeue_job` resets or preserves attempts.

The demo handlers intentionally fail:

- `demo_success` succeeds on attempt 1,
- `demo_flaky` fails twice then succeeds,
- `demo_permanent_failure` dead-letters after max attempts.

Celery keeps the same idempotency key and a SQLite shadow for visibility, but
distributed exactly-once is not claimed. Handlers must be idempotent because a
broker can deliver a message more than once.

## 8. Evaluation methodology

- Fixed JSONL dataset, 41 tasks, schema-validated and duplicate-id checked.
- Each task declares expected route, outcome, approval expectation, optional
  seeded memory, tool-failure injection, and response assertions.
- Every task runs with a cleared business-state snapshot in a temporary DB.
- Routing is measured from `route_history[0]` (the supervisor handoff), not the
  final active route, because a worker may legitimately move to clarification.
- Approval precision/recall use explicit true/false expectations; tasks with
  `expected_approval=null` are excluded from that confusion matrix.
- Queue metrics come from real jobs executed in the same run.
- Reports record the provider, dataset hash, timestamps, latency, and per-task
  results. The rule-based report is explicitly labelled non-LLM.

## 9. Security notes

- No authentication or RBAC. Do not expose the API publicly as-is.
- Prompt-injection text is treated as data; policy lives outside the model.
- Sensitive request previews are masked/truncated in events.
- `GEMINI_API_KEY` is read from the environment (`.env` locally, project
  environment variables on Vercel/Render), sent only in the `x-goog-api-key`
  header, and excluded from `describe`, task rows and logs.
- The console is a static SPA on a different origin, so the API sends CORS
  headers. Set `CORS_ALLOW_ORIGINS` to explicit origins for a private deployment.
- API-key auth (`API_KEY`/`API_KEYS`) is compared in constant time and skips
  CORS preflight requests, which never carry the key.
- The API binds to localhost by default in docs; Docker binds 0.0.0.0 for the
  container, so put it behind a trusted network.
- SQLite files contain synthetic data only, but treat them as sensitive if you
  replace the dataset.

## 10. What I would do next

1. Add API authentication and reviewer roles.
2. Move all repositories to PostgreSQL for multi-process deployments.
3. Add a real ticket/CRM adapter behind the same tool interface.
4. Add property-based tests for refund arithmetic and approval state machines.
5. Run the full Ollama suite in CI with a pinned model and record variance
   across seeds/temperatures.
6. Add OpenTelemetry traces instead of only structured logs.

## 11. High-level design (HLD)

Components:
- **UI (React SPA)**: reviewer console, static files, HTTP client only.
- **API (FastAPI)**: routes, validation, dependency injection.
- **Runtime**: composition root; owns DB, memory, provider, toolbox, graph, queue.
- **Graph (LangGraph)**: supervisor + workers + approval gate; checkpointed in SQLite/Postgres.
- **Toolbox**: trusted policy enforcement for refunds, billing, KB.
- **Database (SQLite/Postgres)**: business tables, approvals, memory, jobs.
- **Queue**: durable job execution with retries/idempotency.
- **Provider**: pluggable LLM interface (rule-based, Gemini, Ollama).

Data flow: Request → validate_input → supervisor → worker → validate_result → (approval gate?) → finalize → memory_update → response. Approvals pause via interrupt and resume via Command.

## 12. Low-level design (LLD)

- `WorkflowState` TypedDict with reducers for audit lists.
- `GraphDeps` dataclass injected into nodes via partial.
- `Toolbox` methods: lookup_customer, check_billing, prepare_refund, execute_refund, troubleshoot, add_case_note.
- `Database` repositories: tasks, events, memory, approvals, refunds, case notes, jobs, attempts.
- `MemoryService` scopes: user (case_id=None) and case (case_id).
- `Runtime` methods: run_task, decide_approval, remember/recall, enqueue_job, run_due_jobs, health.
- Checkpointer: SqliteSaver/PostgresSaver keyed by thread_id.
- Queue: SQLiteJobQueue with BEGIN IMMEDIATE claiming; CeleryJobQueue adapter.

Deployment: one Vercel project with two services (Vite static console + FastAPI
function, `/api/*` routed to the backend); Docker Compose runs the API with a
persistent volume plus nginx serving the console; Render hosts the API alone
when split. The console's API origin is a Vite build-time value
(`VITE_API_BASE`). On serverless, SQLite is redirected to `/tmp` and the queue
worker is disabled because instances are ephemeral and the filesystem is
read-only elsewhere.
