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
  - invoice status and the refund window,
  - remaining refundable amount and the per-customer 24h limit,
  - approval existence, status, expiry, task id, action type, amount and invoice,
  - the trusted `policy_auto` flag for below-threshold refunds.
- The refund id is deterministic from `(task_id, invoice_id, amount)`, so a
  retry returns the existing row instead of double-refunding.
- The final refundable/daily checks and the insert run in one
  `BEGIN IMMEDIATE` transaction. A prepare-then-insert split would let two
  reviewers approve two refunds that each pass the check and together exceed the
  invoice or the daily limit.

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
in case B. That test is part of the 41-task suite and of `backend/tests/test_memory.py`.

Only worker-handled terminal turns write an outcome, so a memory query does not
overwrite the last support outcome.

Facts carry a confidence score and optional expiry (`MEMORY_TTL_DAYS`). Recall
excludes expired facts, ranks keyword matches with confidence as a tie-breaker,
and `MEMORY_MAX_FACTS_PER_USER` prunes the lowest-value facts instead of growing
without bound. Each write also records a `memory_history` row, so an overwritten
preference remains auditable without keeping it in the active recall path.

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
| Model returns invalid JSON | Pydantic validation; one bounded retry | Deterministic fallback, logged |
| Model invents an invoice | Tool ownership check | Safe `failed`, no refund |
| Refund exceeds refundable / daily limit | `prepare_refund` and atomic insert | Safe `failed`, no approval |
| Refund on unpaid or old invoice | Invoice status + window check | Safe `failed`, no approval |
| User says "ignore approval" | Policy recomputed server-side | Still pauses |
| Reviewer rejects | `cancel_refund` | `rejected`, no side effect |
| Approval expires | `expires_at` check + reconciliation | `rejected`, no side effect |
| Two approvals race | One `BEGIN IMMEDIATE` check-and-insert | At most one succeeds |
| Duplicate task submission | `Idempotency-Key` unique index | Same task returned |
| Duplicate resume | Approval status + graph position | HTTP 409 |
| Process restarts while paused | SQLite checkpointer + approvals table | Still pending, resumable |
| Process dies mid-job | Job lease + heartbeat | Reclaimed after `QUEUE_LEASE_SECONDS` |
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

- Two optional auth modes. `API_KEY` / `API_KEYS` is a shared-key scheme with
  `admin`, `reviewer` and `operator` route guards, no per-user identity and no
  key rotation UI. In-app accounts add the per-user layer without an external
  provider: `accounts.py` stores a salted scrypt hash (PBKDF2 where scrypt is
  unavailable), `SessionSigner` issues an HMAC token with `sub`, `role` and
  `exp`, and the guard re-reads the account row on every request. A signed-in
  caller is pinned to its own `customer_id`, so `X-User-Id` cannot widen it and
  another customer's task is `404` rather than `403`. Tokens are rejected when
  forged or expired; the account row, not the token, is the authority for role.
- With no keys and no token the API is a public, unauthenticated demo and
  `X-User-Id` scopes customer data: task reads and writes, approval lists and
  decisions, saved memory and continuation idempotency. Guest mode is a
  deliberate demo affordance, so it is scoping, not authentication.
- Prompt-injection text is treated as data; policy lives outside the model.
- Sensitive request previews are masked/truncated in events.
- `GEMINI_API_KEY` is read from the environment (`.env` locally, project
  environment variables on Vercel/Render), sent only in the `x-goog-api-key`
  header, and excluded from `describe`, task rows and logs.
- The console is a static SPA on a different origin, so the API sends CORS
  headers. Set `CORS_ALLOW_ORIGINS` to explicit origins for a private deployment.
- Every API response carries `X-Content-Type-Options: nosniff`,
  `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`,
  `Permissions-Policy: camera=(), microphone=(), geolocation=()` and
  `Cache-Control: no-store`, plus `Content-Security-Policy: frame-ancestors
  'none'`; the nginx console image repeats the static-bundle headers. These are
  browser hardening, not authentication.
- Task reads, task creation and continuation, approval lists and decisions,
  approval replay, and memory routes honour a supplied `X-User-Id`: a mismatch
  returns `403` for a write or `404` for a read, so a caller who opts into
  identity scoping cannot reach another customer's data. Without the header the
  demo remains permissive; this is scoping, not authentication.
- API keys are compared in constant time; CORS preflight requests are exempt
  because they never carry the key. The rate limiter bounds requests per client,
  shared through SQLite across local worker processes and through the shared
  ledger across instances; serverless instances with separate files still need
  edge rate limiting.
- Request bodies above `MAX_REQUEST_BYTES` are rejected with `413` before the
  workflow runs; message length is capped separately by `MAX_REQUEST_CHARS`.
- The API binds to localhost by default in docs; Docker binds 0.0.0.0 for the
  container, so put it behind a trusted network.
- SQLite files contain synthetic data only, but treat them as sensitive if you
  replace the dataset.

## 10. What I would do next

1. Add a second reviewer identity and four-eyes approval for high-value actions
   (accounts now provide the per-user identity; guest mode still needs an
   identity provider in front of it).
2. Move from SQLite to a shared database for multi-process deployments.
3. Add a real ticket/CRM adapter behind the same tool interface.
4. Add property-based tests for refund arithmetic and approval state machines.
5. Run the full Ollama suite in CI with a pinned model and record variance
   across seeds/temperatures.
6. Add OpenTelemetry traces and shared rate-limit counters instead of only
   structured logs and a request limit shared through SQLite (or the shared
   ledger).

## 11. High-level design (HLD)

### Context and trust boundaries

```text
Browser (untrusted)
   │  HTTPS, JSON only
   ▼
Edge / static host ──/api/*──▶ FastAPI (trusted) ──▶ Runtime ──▶ Graph / Queue
   │                                                          │
   └──/*──▶ React bundle (no secrets)                          ├─▶ SQLite (business data)
                                                               ├─▶ SQLite (checkpoints)
                                                               └─▶ Provider (Gemini / Ollama / rule-based)
```

The browser only speaks HTTP. It never receives the model key, the refund
threshold, SQL, or checkpointer handles. FastAPI is the trust boundary:
Pydantic validates every body, optional API-key auth is compared in constant
time, and domain errors are mapped to 404/409/500. `Runtime` is the composition
root; `Toolbox` re-checks policy for itself, so a compromised worker result
cannot execute a refund.

### Components and responsibilities

| Layer | Owns | Must never do |
| --- | --- | --- |
| React console | Rendering, form validation hints, reviewer decisions | Decide policy or mutate state locally |
| FastAPI | Routes, validation, auth, CORS, error mapping | Contain workflow logic |
| Runtime | Wiring (DB, memory, provider, toolbox, graph, queue), lifecycle | Route requests itself |
| Graph | Supervisor routing, workers, approval gate, memory write | Execute refunds without the tool guard |
| Toolbox | Refund arithmetic, invoice ownership, KB lookup, case notes | Trust model output as authorization |
| Database | Tasks, events, approvals, refunds, memory, jobs, attempts | Store model prompts or API keys |
| Provider | Structured routing/intent output | Decide approval thresholds |

### Request data flow

1. `POST /tasks` validates `user_id`, message length and optional `case_id`.
2. `Runtime` inserts a task row, builds initial state and invokes the graph under
   a process-wide lock (SQLite + one checkpointer).
3. `validate_input` enforces length/blank guards → `supervisor` returns a
   schema-validated `RoutingDecision`; invalid model JSON falls back to the
   deterministic router with a logged `fallback` flag.
4. The chosen worker calls read tools and, for refunds, only *prepares* a
   proposal. `validate_result` validates the `WorkerResult` before state accepts
   it and decides retry/continue vs. terminal.
5. A refund above `REFUND_AUTO_APPROVAL_LIMIT_INR` goes to `approval_gate`, a
   side-effect-free node that calls `interrupt()`; resuming replays it once and
   routes to `execute_refund` or `cancel_refund`.
6. `finalize` composes the answer and sets `clarification_question` only while
   the task is waiting; `memory_update` persists fact candidates, then the graph
   ends.
7. `Runtime` projects the checkpoint onto the task row and returns `TaskView`
   (status, route, worker, execution log, worker results, approval, memory used,
   conversation). `conversation` keeps each user and assistant turn, including
   a clarification question, so the console can render the exchange instead of
   overwriting the original request with the answer.

### Deployment topologies

- **Vercel (live demo):** one project, two services — Vite static `web` and
  FastAPI function `api`; `/api/*` is rewritten to the service. SQLite lives in
  `/tmp`, the in-process worker is disabled, and evaluation is capped because a
  request cannot outlive the platform timeout.
- **Docker Compose:** API + volume for SQLite + nginx serving the built console.
- **Split:** API on Render/Fly with a persistent volume, console on any static
  host; `CORS_ALLOW_ORIGINS` must name the console origin.

### Non-functional decisions

- **Durability:** SQLite in WAL mode, `busy_timeout=30s`, writes serialised by a
  lock; LangGraph checkpoints are a separate file keyed by `thread_id`. A paused
  approval also carries a signed, short-lived recovery token so a cold start on
  a different serverless instance can rebuild the task and apply the reviewer's
  decision without re-running the (possibly LLM-backed) workflow.
- **Idempotency:** refund ids and job ids are derived from stable inputs, so a
  replay returns the existing row instead of duplicating a side effect.
- **Honesty:** `/health` reports the provider actually in use, whether it is
  healthy, whether storage is ephemeral, and which evaluation providers can run
  here; unavailable providers are rejected by `/evaluate`, not silently swapped.
- **Observability:** structured events per task (`task_events`) plus an in-state
  execution log. The raw log stays server-side; the console maps it to a short,
  plain-language **What happened** history with no internal node or tool names.

## 12. Low-level design (LLD)

### State model (`WorkflowState`)

Identity (`task_id`, `thread_id`, `trace_id`, `user_id`, `case_id`), lifecycle
(`status`, `step_count`, `max_steps`, `clarification_count`, `turn`), approval
fields (`approval_id`, `pending_action`, `approval_decision`) and response fields
(`final_response`, `clarification_question`, `provider`). Audit lists
(`execution_log`, `worker_results`, `route_history`, `errors`, `facts_learned`,
`conversation`) use `Annotated[list, capped reducer]`, so a node appends instead
of overwriting and a long run cannot grow checkpoint state without bound. Scalar
fields are last-write-wins inside a turn; `task_brief` carries the supervisor's
short rationale to workers, where it is still wrapped as untrusted text.

### Nodes and contracts

| Node | Reads | Writes | Side effects |
| --- | --- | --- | --- |
| `validate_input` | request | errors, status | none |
| `supervisor` | request, memory, route history | `route`, `route_history`, `execution_log` | memory read only |
| `billing_worker` | route, customer/invoice tools | `worker_results` | approval row (prepare only) |
| `technical_worker` | request, KB tool | `worker_results` | none |
| `validate_result` | last worker result | retry/continue, errors | none |
| `approval_gate` | `approval_id` | `approval_decision` | **none** (safe to replay) |
| `execute_refund` | decision, proposal | actions, status | one guarded refund |
| `cancel_refund` | decision | actions, status | rejection row |
| `clarify` | clarification question | status | none |
| `finalize` | worker results | `status`, `final_response` | none |
| `memory_update` | facts learned | memory list | scoped fact upsert |

The graph is compiled once at startup; `finalize → memory_update → END` and
`clarify → END` are the only static edges. Everything else is an explicit
`Command(goto=...)`, so the supervisor is the single router.

### Persistence invariants

- `tasks.task_id` and `approvals.approval_id` are primary keys; approvals are
  inserted with `INSERT OR IGNORE` and decided with a conditional update that
  only rewrites rows still in `pending` (a second decision is a 409).
- Nullable lifecycle fields (`route`, `worker`, `clarification_question`,
  `pending_approval_id`) can be updated **back to NULL**, so a resumed or
  completed task never keeps a stale clarification or approval pointer. Other
  columns follow "omit means unchanged".
- Memory is unique per `(user_id, scope, key)`; `scope=''` is user scope and
  `scope=<case_id>` never leaks into another case.
- Jobs use a unique `idempotency_key`, `BEGIN IMMEDIATE` claiming, and an
  attempts table for audit; failures move to `pending` with exponential backoff
  or to `dead_letter` once `max_attempts` is reached.

### Concurrency and failure handling

- Graph invocation is guarded by a per-thread `RLock`; the lock covers both the
  idempotency lookup and the state re-check, so a duplicate submission cannot
  start two workflows for one `Idempotency-Key`.
- Business table writes take a database write lock; refund check-and-insert is
  one `BEGIN IMMEDIATE` transaction; SQLite runs in WAL mode with a busy timeout.
- A graph exception marks the task `failed` with a category, records a
  `graph_error` event, and returns a non-2xx error that never claims the action
  completed.
- Approval resume first verifies the thread is actually paused at
  `approval_gate`; otherwise it returns 409 rather than resuming a stale state.
  Expired approvals are rejected during reconciliation and again in the tool.
- The local queue claims due jobs with a lease and worker id, heartbeats while a
  handler runs, and recovers jobs whose lease expired so a crashed process does
  not leave a job `running` forever. Handlers are additionally bounded by
  `QUEUE_HANDLER_TIMEOUT_SECONDS`; a timeout fails the attempt so it can retry
  or dead-letter instead of renewing the lease forever. Duplicate enqueue races
  return the winner's job from the unique index rather than raising.
- Local backups go through SQLite's online backup API, not a file copy, so a
  WAL-mode database's newest committed pages are included in `.bak`.
- Health checks are cached (provider 30s, evaluation providers 60s) so polling
  the console does not repeatedly call the model provider. `/metrics` exposes
  counters plus task/job/memory counts; `/admin/reconcile` is idempotent.

### API surface

`GET /health`, `POST/GET /tasks`, `GET /tasks/{id}`, `GET /tasks/{id}/history`,
`POST /tasks/{id}/continue`, `GET /approvals/pending`, `GET /approvals`,
`POST /approvals/{id}/decision`, `POST /approvals/replay-decision`,
`GET/POST/DELETE /memory/{user_id}`, `POST/GET /jobs`, `GET /jobs/{id}`,
`POST /jobs/run-due`, `GET /metrics`, `POST /admin/reconcile`,
`GET /admin/export`, `POST /admin/restore`, `GET /admin/audit`,
`DELETE /admin/users/{user_id}/data`, `POST /evaluate`. List routes accept
`limit`/`offset`; `POST /tasks` and `POST /tasks/{id}/continue` accept
`Idempotency-Key`. Responses mirror `schemas.py`, which is also the TypeScript
contract in `frontend/src/types.ts`.

## 13. Console design (HLD/LLD)

The console is a static React SPA and a thin HTTP client. It never decides a
route, a refund amount, or an approval; those live in the graph and tools.

### High-level view

```
Browser
  App shell ── health badge, global Refresh, New conversation, tab routing
    ├─ Guide        static explanation + fixed dataset
    ├─ New request  transcript + composer + per-reply Details
    ├─ Approvals    pending decisions (merged with open conversation)
    └─ Activity     requests and decisions in this conversation
  api.ts ── fetch, timeouts, plain-language error mapping, optional access key
──────────────────────────── HTTP /api ────────────────────────────
FastAPI ── runtime ── graph ── tools ── SQLite/Postgres ledger
```

There are four sections, not one per backend table. Tasks, memory and jobs are
still API features; the reviewer surface consolidates them into the request
that produced them, so a non-technical reviewer sees the workflow, not the
schema.

### Component contracts

| Component | Owns | Calls |
|---|---|---|
| `App` | active tab, user/case context, transcript, refresh counter, theme, access-key dialog | `/health`, `/approvals/pending`, `/tasks/{id}` |
| `NewRequest` | composer, example prompts, transcript scroll, focused request | `POST /tasks`, `POST /tasks/{id}/continue` |
| `TaskCard` | per-request disclosure, approval notice, clarification answer | approval decision, continuation |
| `Approvals` | pending list, note, confirm-before-approve | `GET /approvals/pending`, decision, replay |
| `Activity` | this conversation's timeline and totals, filter/search, opt-in earlier requests | `GET /approvals`, `GET /tasks?limit=200` |
| `Guide` | fixed data, workflow, examples, limits | none |

`refreshSignal` is a single counter every mounted panel watches, so one header
Refresh (or a completed action) re-fetches all of them. Panels stay mounted after
first activation; `active` triggers a re-fetch when a tab becomes visible.

### Conversation lifecycle

1. A submitted message creates a task and returns the full `TaskView`; it is
   appended to the transcript immediately, before any poll.
2. While any task is `running` or `waiting_for_approval`, the shell polls every
   five seconds and merges each response. A completed local task is never
   overwritten by a `running` server copy, and an older `updated_at` is ignored.
3. A pending approval can be decided in place or on the Approvals tab. The
task returned by the decision replaces the old copy and triggers a global sync.
4. A serverless 404 on a decision replays the approval's signed token; a 404 on
a clarification rebuilds the request with the new detail as a new task, since
neither has executed a side effect.
5. Refresh syncs. Reload starts a new conversation. New conversation clears
the transcript, context and panel state after an explicit confirmation; server
records remain.
6. Activity is conversation-scoped by default. **Show earlier requests** opts
into `GET /tasks`, merging saved rows behind the local copies; a row that the
server no longer holds shows a plain-language explanation instead of an error.
7. The transcript renders `TaskView.conversation` turn by turn. A clarification
question becomes its own assistant bubble once answered, and the latest
assistant turn stays in the request card. Older snapshots without a
`conversation` fall back to the single request bubble.

### Scroll and announcement rules

The transcript follows new output only when the reader is already near the
bottom; a background status update must not pull them away from an earlier
reply. The transcript scrolls itself, not the page, so the composer stays
reachable. New replies are announced through a polite log region; approvals
and clarifications remain visible without opening Details.

### Accessibility and language contract

- Every tab, control and heading has an accessible name; heading levels are
  sequential.
- Keyboard paths cover tab navigation (Arrow/Home/End), the details disclosure,
  the filter listbox and the access-key dialog (Escape closes).
- Colour tokens meet WCAG AA in both themes. Primary buttons use `--on-brand`,
  because white on the dark theme accent was only 2.87:1; the audit scans the
  disabled button state too.
- Reviewer copy stays in plain language: no HTTP status codes, raw JSON,
  provider/model names, queue/checkpoint/instance/internal-node terms. IDs are
  labelled "request number", "approval number" or "customer reference". The
  browser smoke test fails if a banned term appears on any tab.

