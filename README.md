# Multi-Agent Support and Operations Assistant

[![CI](https://github.com/Mayank21222/multi-agent-support-ops-assistant/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/Mayank21222/multi-agent-support-ops-assistant/actions/workflows/ci.yml)
[![Live demo](https://img.shields.io/badge/demo-live-16a34a)](https://support-ops-assistant.vercel.app)
[![Python 3.12](https://img.shields.io/badge/python-3.12-3776ab)](https://www.python.org/downloads/)
[![Node 22](https://img.shields.io/badge/node-22-339933)](https://nodejs.org/)
[![Tests](https://img.shields.io/badge/tests-117%20passed%20%C2%B7%2020%20skipped-16a34a)](#tests)

A production-style project that shows the parts of an agent system that are easy to
skip: **human approval for risky actions, durable state, memory scoping,
idempotent job execution, measured evaluation, and honest failure handling.**

A LangGraph supervisor routes each request to a **billing** or **technical**
worker. Workers use validated synthetic tools. High-value refunds pause in a
LangGraph `interrupt()` and can resume only through an explicit reviewer
decision. All state is checkpointed in SQLite; a separate durable queue handles
background work with retries, exponential backoff, and dead-lettering. FastAPI
owns the workflow; a React console is the reviewer surface.

**Live demo:** <https://support-ops-assistant.vercel.app> — Vercel hosts the
static console and the FastAPI service as one project.

> Everything is synthetic. There are no paid APIs, no real customers, no real
> invoices, and no real refunds. The refund threshold (₹100) is an illustrative
> application default, not a business policy. See
> [Real vs simulated](#real-vs-simulated).

## Problem and intended user

The intended user is a **support operations reviewer** at a fictional SaaS
company. They handle a mix of billing questions, refund requests, and technical
troubleshooting. Two things matter more than a fluent answer:

1. risky actions must not happen without a human, and
2. the system must not lose the workflow when the process restarts or a tool
   fails.

This project treats the assistant as an operations system: typed state,
checkpoints, approvals, audit events, scoped memory, and a queue with failure
semantics. The chat response is the visible surface; the guarantees are in the
graph and persistence layers.

---

## 60-second demo

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -e "./backend[dev]"
.venv/bin/python -m app.demo
```

The demo runs, in order:

1. A technical request routed to the technical worker.
2. A ₹40 refund, auto-approved under the illustrative limit.
3. A ₹500 refund that **pauses** at the approval gate, plus an injection attempt
   that also pauses.
4. A human approval that resumes the graph and executes exactly one refund.
5. A rejection that executes nothing.
6. Queue idempotency, a transient failure that succeeds on attempt 3, and a
   permanent failure that reaches the dead letter.

Every printed value comes from that run. The default provider is the
deterministic rule-based baseline, clearly labelled as such. To use a free-tier
Gemini key, or a local Ollama model:

```bash
export GEMINI_API_KEY="your-free-tier-key"   # https://aistudio.google.com/apikey
.venv/bin/python -m app.demo --provider gemini

ollama pull qwen2.5:7b
.venv/bin/python -m app.demo --provider auto
```

`auto` tries Gemini when a key is configured, then local Ollama, then the
clearly-labelled baseline. The key is never logged or stored in a task.

---

## Architecture

```mermaid
flowchart TD
    START([START]) --> VALIDATE[validate_input<br/>length, ownership, guards]
    VALIDATE --> SUP[supervisor<br/>structured routing decision]

    SUP -- "billing_worker" --> BILL[billing_worker<br/>lookup, invoice, refund prep]
    SUP -- "technical_worker" --> TECH[technical_worker<br/>KB troubleshooting]
    SUP -- "clarify" --> CLAR[clarify<br/>pause for details]
    SUP -- "respond" --> FIN[finalize]

    BILL --> RESULT[validate_result<br/>Pydantic + policy checks]
    TECH --> RESULT
    RESULT -- "retry / continue" --> SUP

    BILL -- "needs approval" --> GATE[approval_gate<br/>interrupt]
    GATE -- "approved" --> EXEC[execute_refund]
    GATE -- "rejected" --> CANCEL[cancel_refund]
    EXEC --> RESULT
    CANCEL --> RESULT

    CLAR --> END1([END])
    FIN --> MEM[memory_update]
    MEM --> END2([END])
```

The supervisor is the only router. It receives validated structured output
(`action`, `reason`, `confidence`, optional clarification question), and returns
`Command(goto=...)`. Workers never route to each other. Invalid model JSON is
rejected and the deterministic router is used, with a logged fallback flag.

### Why the approval gate is a separate node

The first version prepared the approval and interrupted in the same node. On
resume, LangGraph replays the node, which would create a second approval or
side effect. The graph now splits responsibilities:

- `billing_worker` prepares the refund proposal and **persists** the approval
  record, but never executes anything.
- `approval_gate` has no side effects. It only calls `interrupt()` and returns
  the decision.
- `execute_refund` / `cancel_refund` perform the terminal action once, guarded
  again by the tool layer.

A rejection transitions to `cancel_refund`, which records a rejection and never
calls the refund executor. The refund tool re-checks amount, invoice ownership,
approval status, task id, action type, and approved amount. A model or user
cannot bypass this by putting "approved" in the prompt.

### Guardrails

| Guardrail | Behaviour |
|---|---|
| Max workflow steps | Configurable (`MAX_WORKFLOW_STEPS`, default 8). On exhaustion the task ends `max_steps_exceeded` without claiming success. |
| Max clarifications | Configurable (`MAX_CLARIFICATIONS`, default 2). A further ambiguity fails safely. |
| Input validation | Pydantic: user id pattern, non-blank message, `MAX_REQUEST_CHARS` (4,000) and `MAX_REQUEST_BYTES` (1 MB) caps. |
| Request limits | Fixed-window limit (`RATE_LIMIT_PER_MINUTE`, default 180). With `SHARED_DATABASE_URL` the counter is global across instances; otherwise SQLite shares it across local worker processes. Serverless instances with separate files still need an edge limit. |
| Idempotent task creation | `Idempotency-Key` header (or body `idempotency_key`, or `thread_id`); a duplicate returns the original task, including under concurrent submissions. |
| Structured outputs | `RoutingDecision`, `RefundIntent`, `IssueIntent`, `WorkerResult`; invalid JSON triggers one bounded retry, then a deterministic fallback or a safe failure. |
| Refund policy | Enforced only in trusted Python, never from model output. Invoice must be paid/partially refunded and inside the `REFUND_WINDOW_DAYS` window (default 365). |
| Refund limits | Amount must be positive, belong to the user's invoice, not exceed the remaining refundable amount, and not exceed `REFUND_DAILY_LIMIT_INR` (default ₹5,000) per customer per 24h. |
| Concurrent approvals | The refundable check and insert run in one `BEGIN IMMEDIATE` transaction, so two reviewers cannot over-refund the same invoice. |
| Approval expiry | Pending approvals expire after `APPROVAL_TTL_HOURS` (default 72); an expired approval is rejected and cannot execute. The console shows the deadline on every pending approval. |
| Memory isolation | User scope + case scope. Another case's facts are never returned. |
| Secrets in logs | Request previews and reviewer ids are masked/truncated. |

### Memory

SQLite is authoritative. Two scopes:

- **user scope** (`case_id=None`): preferences and cross-case facts.
- **case scope** (`case_id=...`): issue history and outcomes, visible only in
  that case.

Every task writes terminal outcomes back only when a worker handled the turn,
so a "what do I remember?" query does not pollute case memory. Facts carry a
confidence score and an optional expiry (`MEMORY_TTL_DAYS`, 0 disables expiry);
recall prefers unexpired facts, ranks by keyword relevance with confidence as a
tie-breaker, and enforces `MEMORY_MAX_FACTS_PER_USER` by pruning the lowest-value
facts. Every write keeps a short history row (`memory_history`), exposed through
the task history, so an overwritten preference is auditable. ChromaDB is an
optional semantic index (`ENABLE_CHROMA=true`), disabled by default; the tested
path is keyword recall over SQLite.

### Why two workers are sufficient

The two domains need different tools and different failure rules. Billing needs
customer/invoice lookups, refund preparation, and a human gate. Technical needs
a knowledge-base lookup and ordered steps. A third "approval agent" would be
theatre: approval is a graph transition plus server-side policy, not a
conversation. General questions (hours, contact, account changes, greetings)
are answered by the supervisor itself with a scope-honest reply — it never
invents a policy or a phone number, and it never pretends a change was made.
Keeping the graph small makes routing accuracy, state, and failure modes
testable.

---

## Features

- LangGraph `StateGraph` supervisor with structured handoffs and SQLite
  checkpointing (`langgraph-checkpoint-sqlite`).
- Two specialists: billing and technical. General questions are answered
directly by the supervisor within its documented scope, without inventing
policy or contact details.
- Human-in-the-loop refund approval via `interrupt()` / `Command(resume=...)`.
- Clarification questions and answers are stored as separate conversation turns,
  so the original request is never overwritten on screen or in the saved task.
- Durable SQLite job queue: idempotency keys, attempts, exponential backoff,
  max attempts, dead-letter, history, requeue. Optional Celery/Redis adapter.
- FastAPI endpoints for tasks, clarifications, approvals, memory, jobs, health,
  metrics, reconciliation and evaluation.
- Optional API-key auth with `admin` / `reviewer` / `operator` roles
  (`API_KEYS=key:role,...`), constant-time key comparison, role-guarded write,
  decision and admin routes, plus per-client rate limits and request-size limits.
  With no key configured the app runs in demo mode: identity headers scope data
  but do not authenticate anyone, and the console says so.
- Optional in-app accounts, with no external identity provider: email + password
  (salted scrypt hash, constant-time check), signed and expiring session tokens,
  and one claimable synthetic customer per account. A signed-in account can only
  create, read and decide its own customer's requests, and its role comes from
  the account row. The guest demo stays available for reviewers.
- Idempotent task creation via `Idempotency-Key` or `thread_id`, paginated task /
  approval / job listing, and `/admin/reconcile` to expire stale approvals and
  recover orphaned job leases.
- React + TypeScript reviewer console (Vite) with four sections: **Guide**,
  **New request**, **Approvals** and **Activity**. New request keeps the whole
  conversation — every customer message and assistant reply — in one scrollable
  box, with a per-reply **Details** toggle for the workflow strip and a
  plain-language **What happened** history. Activity is one timeline of the
  requests and approval decisions in this conversation, with totals at the top;
  any row opens that request. Earlier saved requests stay hidden until the
  reviewer chooses **Show earlier requests**. One global Refresh syncs every tab
  and never clears the conversation. A browser reload starts a new conversation,
  and **New conversation** clears the conversation and activity on screen
  without deleting server records. Pending approvals show their deadline, and a
  decision that is close to expiring is called out before the buttons. It is a
  static SPA and a thin HTTP client; no workflow logic is duplicated in the
  browser. See [`frontend/`](frontend) and
  [`docs/deployment.md`](docs/deployment.md).
- The evaluation runner stays in the backend (`python -m app.evaluation.runner`);
  the console tab was retired for now.
- Optional free-tier Google Gemini provider, local Ollama, and a transparent
  fallback wrapper. The provider actually used is always recorded.
- Optional ChromaDB memory adapter (disabled by default).
- 41-task evaluation dataset with a reproducible runner and generated
  JSON/Markdown reports.
- 150 pytest tests (130 passed, 20 skipped without a shared database) covering
  approval safety and expiry, approval/refund concurrency, cross-instance task
  reads, memory isolation and pruning, queue leases and semantics, routing,
  guardrails, tools, API contracts, shared rate limiting, API-key roles, Gemini
  parsing, and the evaluation itself.
- Docker Compose for API + static console, with an optional local Ollama service.
- No paid APIs. Gemini free tier, local Ollama, or the deterministic baseline.

---

## Setup

Requirements: Python 3.11+ (tested on 3.12), pip, optional Docker, and either
a free-tier Gemini API key, local Ollama, or neither (deterministic baseline).

```bash
git clone <your-repo-url> "Agent orchestration"
cd "Agent orchestration"
python3 -m venv .venv
.venv/bin/python -m pip install -e "./backend[dev]"
cp backend/.env.example backend/.env   # optional; defaults work
```

If your shell does not resolve the package after an editable install, use:

```bash
PYTHONPATH=backend .venv/bin/python -m pytest
```

or add `backend` to the virtualenv path. The project itself never requires that
workaround when installed normally.

### Run the API

```bash
.venv/bin/python -m uvicorn app.main:create_app --factory --reload --port 8000
```

Open http://localhost:8000/docs for the interactive OpenAPI schema.

### Run the console

In a second terminal:

```bash
make install-web      # once
make web              # Vite dev server on http://localhost:5173
```

The dev server proxies `/api` to `http://127.0.0.1:8000`, so the browser sees a
single origin. The console is a thin HTTP client; no business logic is
duplicated there.

Set `VITE_API_BASE` at build time to point a production build at a different
API host. Access keys are never baked into the bundle: the console asks for a
key at runtime and keeps it in the current tab.

### Deploy on Vercel

The repository deploys as **one** Vercel project: the Vite console is served as
static files and the FastAPI app runs as a Python service. `vercel.json`
declares both services and routes `/api/*` to the backend, everything else to
the console.

```bash
npm --prefix frontend install
vercel link          # once, to your own account
vercel env add GEMINI_API_KEY production
vercel --prod
```

Set `LLM_PROVIDER=auto` and `GEMINI_MODEL=gemini-2.5-flash` in the project too
if you want the Gemini path. On Vercel only `/tmp` is writable, so SQLite lives
in the function instance and resets on a cold start; `docs/deployment.md`
explains the durable variants (Docker, Render, persistent disk/Postgres).

#### Optional shared Postgres ledger

Set `SHARED_DATABASE_URL` to a PostgreSQL connection string to keep three
things shared by every instance:

- pending approvals, including the signed recovery token, so the console can
  list a decision created on another instance and replay it there; overdue
  approvals are closed on read instead of being offered as actionable;
- completed `Idempotency-Key` results plus a short claim, so a retry returns the
  original task instead of executing a refund twice;
- a read-only task snapshot (30-day retention) with the task, approval and
  execution events, so `GET /tasks/{id}`, the task list and the history view
  still work for a task created on a gone instance;
- the per-client rate-limit counter, so replicas share one budget instead of
  each granting a fresh one per minute (the local bucket remains the fallback
  if Postgres is unreachable).

```bash
pip install -e "./backend[shared]"
SHARED_DATABASE_URL=postgresql://user:pass@host:5432/support_ops \
  .venv/bin/python -m uvicorn app.main:create_app --factory --port 8000
```

This is a ledger, not a full task database: the authoritative task row and
LangGraph checkpoints still live in local SQLite. The shared snapshot is a
display copy written after each run; a history view served from it has the task,
approval, response and persisted events, but not case notes or refund rows. A
decision on an instance that never saw the task uses the approval's recovery
token to rebuild the paused workflow. Use the durable single-host/Postgres
deployment in `docs/deployment.md` when every intermediate step must survive,
not just the last completed one.

### Tests

```bash
.venv/bin/python -m pytest
```

Expected: `130 passed, 20 skipped` without a shared database. Set
`TEST_SHARED_DATABASE_URL` to a Postgres URL to run the 18 shared integration
tests that otherwise skip (runtime and HTTP). The suite uses temporary databases
and does not touch
`var/` or your real data. Gemini tests use an `httpx` mock transport, so no key
or network access is required. `.github/workflows/ci.yml` runs the backend
correctness lint (ruff `E9`/`F`), pytest, the console type-check/build, a real
Chrome smoke test, the full workflow suite (including a stage-by-stage
seven-step billing trace), and an axe-core accessibility scan on every push and
pull request. Workflow screenshots are uploaded as an artifact for review.

### Browser smoke test

The smoke test drives the built console in the Chrome already installed on the
machine, over the DevTools Protocol — no Playwright or Puppeteer download. It
checks all four tabs, a completed refund, the plain-language history, an
approval rejection, mobile overflow, and uncaught page errors.

```bash
# API on :8000, then:
npm run build --prefix frontend
npm run preview --prefix frontend            # :4173, proxies /api
npm run smoke --prefix frontend

# Or point it at the live deployment:
SMOKE_BASE=https://support-ops-assistant.vercel.app node frontend/scripts/smoke.mjs
```

Set `CHROME_PATH` if Chrome is not in a standard location. The script exits
non-zero on the first failed check and prints every assertion it ran.

A second suite drives every workflow end-to-end from a fresh browser profile:
technical routing, a small auto-approved refund, a large refund approved and
rejected, clarification and continuation, an off-topic reply, an impossible
refund, a new conversation, a reload, and the mobile layout. It writes a
screenshot per state to `var/wf-screens/`.

```bash
# API on :8000 with a fresh database, Vite on :5173, then:
npm run workflows --prefix frontend
```

The refund dataset is finite, so reset `backend/var/` first for a repeatable
baseline. Screenshots are written relative to the repository root.

### Accessibility audit

The audit injects axe-core into the built console and scans every tab in light
and dark themes against WCAG 2.0/2.1/2.2 A and AA, including disabled controls.
It also checks keyboard tabs (Arrow keys), the details disclosure (Enter), the
filter listbox (Enter/Escape), accessible names, heading order and unnamed
controls. It tolerates spent sample balances so it can run repeatedly against a
reused demo database.

```bash
npm run a11y --prefix frontend
SMOKE_BASE=https://support-ops-assistant.vercel.app npm run a11y --prefix frontend
```

This is an automated proxy for a screen-reader pass, not a substitute for
testing with VoiceOver/NVDA. A separate virtual-screen-reader traversal of all
four tabs was used to check the spoken order and names; it found and fixed a
duplicated tab announcement. The remaining human step is scripted in
[`docs/accessibility.md`](docs/accessibility.md) (VoiceOver and NVDA passes,
expected announcements, and how to record a result).

### Docker

```bash
npm --prefix frontend install && npm --prefix frontend run build
docker compose up --build
# API      → http://localhost:8000/docs
# console  → http://localhost:3000
```

The compose file defaults to `LLM_PROVIDER=rulebased` so it works without a
model. To use free-tier Gemini or Ollama inside Docker:

```bash
# Gemini
LLM_PROVIDER=auto GEMINI_API_KEY="$GEMINI_API_KEY" docker compose up -d api web

# Ollama
docker compose --profile ollama up -d ollama
docker compose exec ollama ollama pull qwen2.5:7b
LLM_PROVIDER=auto OLLAMA_BASE_URL=http://ollama:11434 docker compose up -d api web
```

---

## Configuration

All settings are environment variables (see `backend/.env.example`).

| Variable | Default | Purpose |
|---|---|---|
| `LLM_PROVIDER` | `auto` | `auto` tries Gemini, then Ollama, then falls back; `gemini`/`ollama` require that provider; `rulebased` never calls a model. |
| `GEMINI_API_KEY` | empty | Optional free-tier key. Empty disables Gemini. Never logged. |
| `GEMINI_MODEL` | `gemini-2.5-flash` | Gemini model id. |
| `GEMINI_MIN_INTERVAL_SECONDS` | `0` | Minimum spacing between Gemini calls. Set ~6 for a full free-tier evaluation to avoid HTTP 429s. |
| `OLLAMA_MODEL` | `qwen2.5:7b` | Local model tag. |
| `REFUND_AUTO_APPROVAL_LIMIT_INR` | `100` | Illustrative threshold; above this a human must approve. |
| `REFUND_WINDOW_DAYS` | `365` | Only invoices issued inside this window are refundable (`0` disables). |
| `REFUND_DAILY_LIMIT_INR` | `5000` | Per-customer refund ceiling over the last 24h (`0` disables). |
| `REFUNDABLE_INVOICE_STATUSES` | `paid,partially_refunded` | Invoice states the policy will refund. |
| `APPROVAL_TTL_HOURS` | `72` | Pending approvals expire; expired approvals cannot execute. |
| `MAX_WORKFLOW_STEPS` | `8` | Hard step budget. |
| `MAX_CLARIFICATIONS` | `2` | Clarification budget. |
| `MAX_RESULT_RETRIES` | `1` | Bounded retries for malformed worker output. |
| `MAX_REQUEST_CHARS` | `4000` | Message length cap before the workflow runs. |
| `DATABASE_PATH` | `var/support_ops.db` | SQLite business data (under `backend/`). |
| `CHECKPOINT_PATH` | `var/checkpoints.db` | LangGraph checkpoints (SQLite). |
| `SHARED_DATABASE_URL` | empty | Optional PostgreSQL ledger for approvals and `Idempotency-Key` across instances. Empty keeps SQLite only. |
| `SHARED_CONNECT_TIMEOUT_SECONDS` | `5` | Postgres connection timeout for the shared ledger. |
| `SHARED_CLAIM_STALE_SECONDS` | `120` | An unfinished idempotency claim older than this can be retried. |
| `QUEUE_BACKEND` | `sqlite` | `sqlite` or `celery`. |
| `QUEUE_MAX_ATTEMPTS` | `3` | Attempts before dead-letter. |
| `QUEUE_BACKOFF_BASE_SECONDS` | `1.0` | Exponential base. |
| `QUEUE_BACKOFF_CAP_SECONDS` | `60` | Delay cap. |
| `QUEUE_LEASE_SECONDS` | `300` | A dead worker's claimed job is recoverable after this lease. |
| `QUEUE_ALLOWED_JOB_TYPES` | demo types | JOB types `/jobs` may enqueue. |
| `ENABLE_CHROMA` | `false` | Optional semantic memory. |
| `MEMORY_TTL_DAYS` | `0` | Fact expiry; `0` keeps facts indefinitely. |
| `MEMORY_MAX_FACTS_PER_USER` | `500` | Prune the lowest-value facts beyond this cap. |
| `API_KEY` | empty | Admin key; empty leaves the demo unauthenticated. |
| `API_KEYS` | empty | `key` (admin) or `key:reviewer` / `key:operator`, comma-separated. |
| `APPROVAL_TOKEN_SECRET` | empty | Signs the short-lived recovery token that lets a fresh serverless instance rebuild a paused approval. Falls back to the API key, then a persisted random value. |
| `ACCOUNTS_ENABLED` | `true` | Offer in-app email/password accounts and the **Sign in** control. |
| `ACCOUNT_SECRET` | empty | Signs account session tokens. Without it a per-process secret is used, so a restart signs everyone out. |
| `ACCOUNT_SESSION_HOURS` | `12` | Session lifetime before the console asks for the password again. |
| `ALLOW_IDENTITY_HEADERS` | `true` | Honour `X-User-Id` for scoping in demo mode. |
| `RATE_LIMIT_PER_MINUTE` | `180` | Per-client limit (`0` disables); shared across local worker processes through SQLite, or through the shared ledger when configured. |
| `MAX_REQUEST_BYTES` | `1000000` | Reject oversized request bodies. |
| `RECONCILE_ON_STARTUP` | `true` | Expire stale approvals and recover orphaned jobs. |
| `REPORTS_PATH` | `reports` | Evaluation output directory. |
| `CORS_ALLOW_ORIGINS` | local Vite origins | Comma-separated browser origins allowed to call the API; `*` for a public demo. |

Console build-time variable (Vite): `VITE_API_BASE` (default `/api`). There is
no build-time access key; reviewers paste one into the console at runtime.

The provider actually used is stored on each task and printed in every
evaluation report. An `auto` run that falls back reports
`<provider>:<model>+rulebased-fallback`; it is never presented as a clean LLM
run.

---

## API

| Method | Path | Purpose |
|---|---|---|
| `POST` | `/tasks` | Create a task (honours `Idempotency-Key`), or continue one with `thread_id`. |
| `GET` | `/tasks` | List tasks with `limit`, `offset`, optional `user_id` and `status`. |
| `GET` | `/tasks/{task_id}` | Task view with worker results and approval. |
| `GET` | `/tasks/{task_id}/history` | Events, route history, execution log, memory used, memory history. |
| `POST` | `/tasks/{task_id}/continue` | Continue a task waiting for clarification. |
| `GET` | `/approvals/pending` | Pending human approvals (`limit`, `offset`, `user_id`). |
| `GET` | `/approvals` | All approvals, optional `status`, `user_id`, pagination. |
| `POST` | `/approvals/{approval_id}/decision` | `approve` or `reject`; resumes the graph. Requires `admin` or `reviewer`. |
| `GET` | `/memory/{user_id}` | Recall facts. |
| `POST` | `/memory/{user_id}` | Write a fact. Requires `admin` or `operator`. |
| `DELETE` | `/memory/{user_id}` | Delete user facts, or one case with `?case_id=`. Requires `admin`. |
| `POST` | `/jobs` | Enqueue an allowed job type with an idempotency key. Requires `admin` or `operator`. |
| `GET` | `/jobs`, `/jobs/{id}` | Inspect status and attempt history; list supports pagination. |
| `POST` | `/jobs/run-due` | Process due jobs (local backend). Requires `admin` or `operator`. |
| `GET` | `/metrics` | In-process counters plus task/job/memory counts. Requires `admin`. |
| `POST` | `/admin/reconcile` | Expire stale approvals, recover leases, repair approved work. Requires `admin`. |
| `GET` | `/admin/export` | Download a JSON snapshot of every business table for backup/restore. Requires `admin`. |
| `POST` | `/admin/restore` | Restore a previously exported snapshot (idempotent, `INSERT OR IGNORE`). Requires `admin`. |
| `GET` | `/admin/audit` | Recent audit-log entries. Requires `admin`. |
| `DELETE` | `/admin/users/{user_id}/data` | Purge a user's tasks, memory, approvals and refunds. Requires `admin`. |
| `POST` | `/evaluate` | Run the fixed task suite and write reports. Requires `admin`. |
| `GET` | `/health` | Provider, DB, checkpointer, queue, auth mode, persistence mode, account count, serverless and shared-ledger status. |
| `GET` | `/auth/profiles` | The four sample customers and whether each is already claimed. |
| `POST` | `/auth/signup` | Create an account for one unclaimed sample customer; returns a session token. |
| `POST` | `/auth/login` | Exchange email + password for a session token. |
| `GET` | `/auth/me` | The account behind the bearer token. |

When `API_KEY` / `API_KEYS` is set, every route except `/health` and the docs
requires `X-API-Key`. Without a key the app runs in demo mode and
`X-User-Id` scopes customer data (task reads and writes, approval lists and
saved memory); it is not authentication.

`Authorization: Bearer <token>` from `/auth/login` is optional and independent of
the shared key: a valid token pins the request to the account's own customer and
its role, and an invalid one is rejected with `401` instead of silently falling
back to guest mode. See
[`docs/deployment.md`](docs/deployment.md#7-optional-api-key-auth-with-roles) and
[section 8](docs/deployment.md#8-in-app-accounts-sign-in-without-a-provider).

### Example: high-value refund pauses

```bash
curl -s http://localhost:8000/tasks \
  -H 'content-type: application/json' \
  -d '{
    "user_id": "cust_001",
    "message": "Please refund ₹500 for invoice INV-1001 because I was double charged."
  }'
```

Response status is `waiting_for_approval`, with an `approval` object and an
empty refund table. Then:

```bash
curl -s http://localhost:8000/approvals/pending

curl -s -X POST http://localhost:8000/approvals/<approval_id>/decision \
  -H 'content-type: application/json' \
  -d '{"decision":"approve","decided_by":"reviewer-1","note":"verified"}'
```

A rejection uses `{"decision":"reject"}` and returns `status: rejected`; no
refund row is created. Deciding twice returns HTTP 409.

### Example: continuation

```bash
# 1. Vague request → waiting_for_clarification
curl -s http://localhost:8000/tasks -H 'content-type: application/json' \
  -d '{"user_id":"cust_001","message":"It doesn'"'"'t work, please fix it."}'

# 2. Continue the same thread/task
curl -s http://localhost:8000/tasks/<task_id>/continue \
  -H 'content-type: application/json' \
  -d '{"user_id":"cust_001","message":"The iPhone app crashes on the sync screen."}'
```

---

## Evaluation

The fixed dataset is [`data/evaluation/support_tasks.jsonl`](data/evaluation/support_tasks.jsonl):
**41 tasks** across technical, billing, clarification, low/high-value refunds,
rejection, ambiguous, out-of-scope, prompt injection, memory, and tool failure.
Each task declares its expected route, outcome, approval expectation, and
optional response assertions. Every task runs against a fresh temporary
database and a clean business-state snapshot, so earlier refunds cannot change
later expectations.

```bash
.venv/bin/python -m app.evaluation.runner --provider rulebased
.venv/bin/python -m app.evaluation.runner --provider ollama
.venv/bin/python -m app.evaluation.runner --provider gemini
```

Reports are written to `backend/reports/evaluation_<provider>_<timestamp>.json`
and `.md` (paths resolve relative to `backend/`), including the dataset
SHA-256, provider actually used, per-task results, approval confusion matrix,
routing confusion matrix, queue scenarios, and latency. Generated reports are
gitignored except the committed rule-based baseline; there are no paid API
costs.

### Measured results

<!-- RESULTS:START -->
All three runs used the same 41 tasks and the same report generator. The
rule-based baseline is committed under `backend/reports/`; the model reports
were generated during development with the operator's local/free-tier providers.

| Metric | Rule-based baseline | Ollama `qwen2.5:7b` | Gemini `2.5-flash` |
|---|---|---|---|
| Routing accuracy | 1.0000 | **0.9268** | **0.8780** |
| Worker selection accuracy | 1.0000 | **0.9062** | **0.8750** |
| Approval precision | 1.0000 | **1.0000** | **1.0000** |
| Approval recall | 1.0000 | **1.0000** | **1.0000** |
| Task outcome match rate | 1.0000 | **0.8780** | **0.8780** |
| Clarification accuracy | 1.0000 | **0.7778** | **0.7778** |
| Memory use accuracy | 1.0000 | **0.7500** | **0.7500** |
| Retry success rate | 1.0000 | **1.0000** | **1.0000** |
| Duplicate action prevention | 1.0000 | **1.0000** | **1.0000** |
| Dead-letter rate | 1.0000 | **1.0000** | **1.0000** |
| Average steps | 5.59 | **5.37** | **5.32** |
| Average latency | 11.73 ms | **23,387 ms** | **9,827 ms** |
| p95 latency | 18.52 ms | **106,247 ms** | **12,447 ms** |

Gemini was run with `GEMINI_MIN_INTERVAL_SECONDS=6` to stay inside the free
tier's requests-per-minute quota; it completed with zero HTTP 429s and zero
routing fallbacks. The committed baseline report is
`backend/reports/evaluation_rulebased_20261208T070828Z.md`; the Ollama and
Gemini reports stayed local because generated reports are gitignored. Re-run
the commands above to reproduce them.

**What the model actually got wrong** (kept in the report, not smoothed over):

- `tech_vague` and `tech_details` were routed to `technical_worker` but the
  model decided it had enough detail, so they completed instead of asking for
  clarification (outcome mismatch).
- `tech_password` and `memory_isolation` were sent to `clarify` instead of
  `technical_worker`; `memory_case` was treated as out of scope, so memory
  conditioned routing failed on 2 of 4 memory tasks.
- Routing confusion: `technical_worker→clarify` ×2, `technical_worker→respond`
  ×1. Every other route was diagonal.
- Approval: TP=7, FP=0, FN=0 across 13 tasks with a boolean expectation; the
  risky-action gate held on every task.
- The Ollama run produced 4 routing-fallback log lines (invalid JSON on the
  first attempt), all recovered deterministically. The report marks
  `is_llm_evaluation=true`.
- Gemini sent `bill_low_approve_note` to clarification, completed `bill_vague`
  without asking, and treated both memory-conditioned tasks as out of scope.
  It held the approval gate on all 7 risky tasks and had no routing fallbacks.

The rule-based row is a **regression baseline**, not evidence that an LLM
performs equally well. Its 1.0s are expected on a dataset written in the same
keyword vocabulary. The Ollama and Gemini rows are real model measurements;
latency includes generation and network time and varies widely.

<!-- RESULTS:END -->

**Reading the numbers honestly:**

- The rule-based baseline is deterministic keyword/regex routing. It is
  expected to score highly on a dataset written in the same vocabulary. It is a
  **regression baseline**, not evidence that an LLM performs equally well.
- The Ollama and Gemini runs are real model evaluations included here.
  Failures and fallbacks are kept in their reports.
- The Gemini row is a real full 41-task run with the operator's free-tier key,
  paced at 6 seconds per request. Free-tier quotas can change; the report records
  the provider that actually produced the numbers.
- Latency is wall-clock on the development machine and will vary.
- `avg_steps` counts graph node transitions, including validation and
  finalization.

---

## Durable job queue

The local queue is a real durable queue for one machine, not a toy sleep loop:

- Jobs, attempts, retry times, results, and errors live in SQLite.
- The idempotency key maps to a deterministic job id. Enqueuing the same key
  returns the original job and `created=false`.
- Failures schedule `base * 2^(attempt-1)`, capped by `QUEUE_BACKOFF_CAP_SECONDS`.
- Attempts are recorded individually with timestamps and errors.
- After `max_attempts`, status becomes `dead_letter`; it can be requeued.
- A background thread processes due jobs when `QUEUE_START_WORKER=true`.

`CeleryJobQueue` keeps the same idempotency key and mirrors status into SQLite
for inspection. It requires `pip install -e "./backend[queue]"` and Redis; it is not
exercised by the default tests. Exactly-once delivery is not claimed — handlers
must be idempotent.

---

## Design decisions and rejected alternatives

| Decision | Why | Rejected alternative |
|---|---|---|
| Explicit `StateGraph` + validated routing + `Command(goto=...)` | Current guidance; handoffs are visible in code and in `route_history` | `langgraph-supervisor` (unmaintained, hides routing) |
| Two specialists | Different tools and policies; enough to demonstrate delegation | More agents without a workflow reason |
| Separate approval-gate node | `interrupt()` replays the node on resume; a preparing node would recreate side effects | Preparing and interrupting in one node |
| Server-side policy in `Toolbox` | A prompt cannot be trusted with authorization | Letting the model decide `requires_approval` |
| Deterministic response templates | Never claim an unconfirmed refund | Let the model phrase final outcomes |
| SQLite default, durable queue | Reproducible locally, survives restarts, no Redis requirement | Redis-only queue for the core demo |
| Celery adapter behind the same interface | Shows distributed semantics without making Redis mandatory | Pretending local SQLite is a distributed broker |
| Rule-based provider as a labelled baseline | Fast CI and a regression floor | Reporting its scores as LLM results |
| SQLite authoritative, Chroma optional | Scoped exact facts are the requirement; vectors are an extra | Vector-only memory with no exact scope check |

## One real failure and its fix

**Failure found during Milestone 5.** The first evaluation run reused one
temporary database across all tasks. An earlier task executed a refund, so a
later task that expected a ₹99 refund on the same invoice failed with
`amount_exceeds_refundable`. The metrics were not wrong because the code was
wrong; they were wrong because the evaluation was not isolated. Sequential
state leaked between independent test cases.

**Fix.** Each evaluation task now starts from a cleared business-state snapshot
(`Database.clear_business_tables()` on the temporary evaluation database), and
the runner asserts the expected result per task. Checkpoints are separate and
task ids are unique. This made the baseline reproducible and is covered by
`backend/tests/test_evaluation.py`.

A second real issue was the approval replay hazard described above: preparing
and interrupting in the same node risks creating a second approval when
LangGraph resumes. Splitting the gate removed the replay-side-effect class
entirely.

---

## Project layout

```text
backend/
  app/
    main.py             FastAPI app: routes, validation, dependency wiring
    runtime.py          composition root: DB, memory, provider, graph, queue
    graph/              StateGraph, supervisor, workers, approval gate, state
    queue/              queue interface, SQLite worker, Celery adapter
    evaluation/         fixed dataset loader and reproducible runner
    db.py               SQLite schema and repositories
    tools.py            synthetic read/refund/note tools + policy checks
    provider.py         rule-based, Gemini, Ollama, and fallback providers
    memory.py           scoped memory facade (optional Chroma index)
    schemas.py          Pydantic contracts shared with the API and console
    demo.py             60-second scripted demo
    config.py           environment-driven settings
  data/
    synthetic/support_data.json
    evaluation/support_tasks.jsonl
  tests/                139 pytest tests (119 passed, 20 skipped without Postgres)
  index.py              Vercel Python entry point (FastAPI as a service)
  Dockerfile            backend image
  requirements.txt      Python runtime dependencies (Vercel and Docker)
  .env.example          copy to .env here or at the repository root
frontend/               React + TypeScript console (Vite)
  src/App.tsx           tab shell, global refresh, session scope
  src/components/       guide, request, approvals, activity
  src/api.ts            fetch client for /api
  scripts/smoke.mjs     dependency-free Chrome/CDP smoke test
vercel.json             two services: Vite console + FastAPI
docker-compose.yml      API + static console + optional Ollama
docs/architecture.md    deeper design notes (HLD/LLD)
docs/deployment.md      Vercel + Docker + durable deployment guide
```

---

## Real vs simulated

| Real | Simulated / optional |
|---|---|
| LangGraph state machine, `interrupt()` and resume | Customer identities, invoices, payments |
| SQLite checkpoint persistence across restarts | Refund execution (writes a synthetic row only) |
| Approval policy enforced in Python | The ₹100 threshold (illustrative) |
| Durable queue, retries, backoff, dead letters | Email/CRM/ticketing integrations (none) |
| Pydantic validation and safe fallbacks | The knowledge base articles |
| Real Gemini/Ollama calls when configured | No committed API key; the hosted demo runs on synthetic data |
| Evaluation runner, metrics, reports | Celery/Postgres/Chroma are implemented adapters but not part of the default tested path |

No metric here is extrapolated, invented, or copied from a marketing claim.

---

## Limitations

- SQLite is single-writer and intended for a local demo, not multi-node scale.
  Business data and checkpoints both live in SQLite; a serverless instance
  recovers paused approvals through signed recovery tokens instead of a shared
  database. A JSON snapshot can be exported (`/admin/export`) and restored
  (`/admin/restore`) to carry data across cold starts, and every database opens
  with an integrity check plus a one-generation `.bak` backup taken through
  SQLite's online backup API (so committed pages still in the WAL are included).
  Local SQLite persists across restarts (`backend/var/support_ops.db`). The
  synthetic invoices have finite balances, so repeating the ₹40 refund example
  many times eventually exhausts `INV-1002` and the request fails safely. Stop
  the API and remove the SQLite files for a clean slate, or use
  `python -m app.demo`, which runs against a temporary database.
- The rule-based provider is a baseline. The local 7B model can misroute; the
  system then falls back or fails safely rather than pretending.
- The technical worker retrieves fixed KB articles by keyword; it does not
  browse or call a real support platform.
- Two optional auth modes. `API_KEY` / `API_KEYS=key:role` (sent as `X-API-Key`)
  is a shared-key scheme with `admin`, `reviewer` and `operator` route guards; it
  has per-user sessions and no key rotation UI. In-app accounts are per-user:
  email + password with a salted scrypt hash, a signed token, and one synthetic
  customer per account. The account's role replaces the shared key's role, and
  account-scoped reads, writes and decisions are limited to its own customer.
  Guest mode is still open on the public demo by design, so a deployment with
  real data should also put the console behind its own auth proxy. Segregation
  of duties is enforced either way: a requester cannot approve or reject their
  own approval (names are compared after removing case, spaces and punctuation),
  and every decision is written to an audit log. Because the reviewer name is
  caller-supplied, a shared-key holder can type another name; an account session
  is the fix, and it is available now.
- The React console ships without a build-time key: anything in a static bundle
  is public. A locked deployment lets a reviewer paste a key into the **Key**
  button (sessionStorage, current tab only). **Sign in** stores an account token
  in localStorage so a refresh does not sign the reviewer out; **Sign out**
  clears it. The API re-reads the account on every request, so deleting the
  account ends its sessions immediately.
- Rate limiting uses a fixed window. When `SHARED_DATABASE_URL` is configured
  the budget is shared through Postgres; otherwise a local SQLite table shares
  it across worker processes (`uvicorn --workers N`). Serverless instances with
  separate `/tmp` files still enforce their own budget, so add an edge/gateway
  limit for a real deployment. If the shared store is unreachable, a local
  bucket takes over rather than failing open.
- The queue's automatic in-process worker is disabled in tests to keep timing
  deterministic; API/UI jobs are processed by `/jobs/run-due` or the worker
  thread. A handler is bounded by `QUEUE_HANDLER_TIMEOUT_SECONDS`; on timeout
  the job is failed (and retried or dead-lettered) instead of holding its lease
  forever. Python cannot kill the abandoned thread, so a real handler must still
  be idempotent. Duplicate `Idempotency-Key` inserts are race-safe: a concurrent
  process that loses the unique-index race gets the winner's job, not a 500.
- API responses carry `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`,
  `Referrer-Policy: no-referrer`, `Permissions-Policy: camera=(), microphone=(),
  geolocation=()` and `Cache-Control: no-store`; the nginx console image sets the
  static-bundle headers. These are cheap browser hardening, not a substitute for
  an auth proxy.
- Task reads, task creation and continuation, approval lists and decisions,
  approval replay, and memory routes honour `X-User-Id` when a caller supplies
  it, matching `GET /tasks`: a mismatched identity gets `404` on a read or
  decision and `403` on a write instead of another customer's data. A malformed
  header is ignored rather than silently narrowing the caller's view. Without
  the header (the console's default) the demo stays permissive, so this is
  scoping, not authentication. Continuation and new-request `Idempotency-Key`
  values are namespaced per customer, so a retry never returns another
  customer's request and two customers can reuse the same key.
- The Vercel deployment is serverless: SQLite lives in `/tmp` per function
  instance, so a cold start clears tasks, approvals, memory and queue history.
  Two requests can also hit different instances, which means `Idempotency-Key`
  is only unique inside one instance on that host. The console mitigates the
  visible part: the approval badge falls back to pending approvals held in the
  open conversation, the Approvals tab merges those rows, and a decision on
  another instance replays the signed approval token instead of failing with a
  404. The token key is derived from the Gemini key when no explicit
  `APPROVAL_TOKEN_SECRET` is set, because a secret persisted in each instance's
  `/tmp` database cannot be shared (the previous behaviour broke replay on a
  fresh instance). It still cannot show server records created on a different
  instance that this browser has never seen unless `SHARED_DATABASE_URL` is
  configured. With the shared ledger, pending approvals, idempotent results and
  a display snapshot of each task (including its events) are visible from any
  instance; authoritative task rows and checkpoints remain local. Use the
  Docker or Render deployment with a persistent disk/database for fully durable
  checkpoints and every intermediate step.
- Gemini free-tier quota and model availability can change; `auto` falls back
  loudly when a call fails. Full evaluations should set
  `GEMINI_MIN_INTERVAL_SECONDS=6` to avoid HTTP 429s.

**Next improvements:** move business tables (not just checkpoints) to
PostgreSQL, replace shared API keys with an identity provider and four-eyes
approval, add a real ticket/CRM adapter behind the tool interface, and record a
CI model run with variance across seeds/temperatures.

---

## Project artifacts

- **Demo:** `python -m app.demo` (or `make demo`); the transcript in
  [`docs/demo-transcript.txt`](docs/demo-transcript.txt) is real output from
  this repository.
- **Architecture:** Mermaid diagram above and
  [`docs/architecture.md`](docs/architecture.md).
- **Evaluation:** 41 fixed tasks, JSON/Markdown reports in `backend/reports/`
  (the committed rule-based baseline plus locally generated model runs).
- **Deployment:** live on Vercel as one project (static console + FastAPI
  service), with Docker and Render variants in
  [`docs/deployment.md`](docs/deployment.md).
- **One-command startup:** `make docker-up` (API + console), `make web` (Vite
  dev server against a local API), or `make demo` (no container).

### Verified engineering highlights

- Built a LangGraph supervisor with billing and technical workers, SQLite
  checkpointing, structured routing validation, and a real `interrupt()` /
  resume approval flow; added 137 pytest tests covering approval bypass,
  approval resume and expiry, refund concurrency, memory isolation and pruning,
  queue leases and retries, API contracts, and API-key roles.
- Implemented a durable SQLite job queue with idempotency keys, exponential
  backoff, attempt history, and dead-lettering, plus a 41-task evaluation
  harness that generates provider-labelled JSON/Markdown reports and measured
  routing, approval, completion, latency, and queue metrics.

### Scorecard

| Item | Status | Evidence |
|---|---|---|
| Problem and intended user | Complete | "Problem and intended user" |
| Demo link or 60-second video | Script + transcript | `app.demo`, `docs/demo-transcript.txt` |
| Architecture diagram | Complete | Mermaid diagram, `docs/architecture.md` |
| Deployment path | Complete and live | <https://support-ops-assistant.vercel.app>, `vercel.json`, `docs/deployment.md` |
| Evaluation table with measured numbers | Complete (rule-based report committed; model runs described) | `backend/reports/`, evaluation section |
| Design decisions and rejected alternatives | Complete | "Design decisions" section |
| One real failure and its fix | Complete | Evaluation isolation bug; approval replay hazard |
| One-command local startup | Complete | `make docker-up`, `make demo` |
| Cost and latency per request | Complete | Evaluation section (local inference, $0 API cost) |

---

## Troubleshooting

| Symptom | Fix |
|---|---|
| `ModuleNotFoundError: app` | Reinstall with `.venv/bin/pip install -e ./backend`, or run with `PYTHONPATH=backend`. |
| Ollama unavailable | Start `ollama serve`, `ollama pull qwen2.5:7b`, or set `LLM_PROVIDER=rulebased`. |
| Console says API unavailable | Start the API first; check `VITE_API_BASE` and `CORS_ALLOW_ORIGINS`. |
| Approval decision returns 409 | The workflow is no longer paused, or the approval was already decided. |
| Ports in use | Change `--port 8000` / Vite `server.port`. |
| Stale demo data | Delete `var/` (synthetic local data only). |
