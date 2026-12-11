# Deploying the console and the API

The system has two deployable pieces:

| Piece | What it is | Needs |
|---|---|---|
| `frontend/` | React + TypeScript SPA (Vite), static files | A static host, an API base URL |
| `backend/app/` | FastAPI service: workflow, approvals, memory, queue | Python, writable storage |

Both can live in one Vercel project, or be split. The browser is always a thin
HTTP client; no routing, approval or queue logic exists in the UI.

## 1. Free-tier Gemini key

1. Open <https://aistudio.google.com/apikey> and create a free API key.
2. Never commit it. Locally put it in `backend/.env` (or a repository-root
   `.env`; both are read, root wins) — gitignored:

   ```dotenv
   LLM_PROVIDER=auto
   GEMINI_API_KEY=your-key
   GEMINI_MODEL=gemini-2.5-flash
   ```

3. Verify without spending money:

   ```bash
   .venv/bin/python -m app.demo --provider gemini
   ```

Free-tier requests are rate-limited. The provider retries HTTP 429 using
Gemini's `Retry-After` / `RetryInfo` delay. For a full 41-task evaluation, pace
the calls so the run stays under the per-minute quota:

```bash
GEMINI_MIN_INTERVAL_SECONDS=6 \
  .venv/bin/python -m app.evaluation.runner --provider gemini
```

`GEMINI_MIN_INTERVAL_SECONDS=0` (the default) is right for interactive use.

`auto` tries Gemini first when a key is present, then a local Ollama model,
then the clearly-labelled deterministic baseline. The provider actually used is
stored on every task and printed in `/health`, the console sidebar and
evaluation reports. A Gemini failure in `auto` is recorded as
`gemini:<model>+rulebased-fallback`; it is never hidden.

## 2. Vercel (one project: static console + Python API)

`vercel.json` declares two [services](https://vercel.com/docs/services):

```json
{
  "services": {
    "web": { "root": "frontend/", "framework": "vite" },
    "api": { "root": "backend/", "framework": "fastapi", "entrypoint": "index:app" }
  },
  "rewrites": [
    { "source": "/api/(.*)", "destination": { "service": "api" } },
    { "source": "/(.*)", "destination": { "service": "web" } }
  ]
}
```

`backend/index.py` is the bridge: it puts the backend package on `sys.path`,
points SQLite at `/tmp`, disables the in-process queue worker, and strips the
`/api` prefix so the FastAPI routes are identical to a self-hosted deployment.

Deploy:

```bash
npm --prefix frontend install          # once
vercel link                            # once, to your account
vercel env add LLM_PROVIDER production # auto
vercel env add GEMINI_MODEL production # gemini-2.5-flash
vercel env add GEMINI_API_KEY production
vercel --prod
```

Then check:

```bash
curl https://<your-app>.vercel.app/api/health
# {"status":"ok","provider":"gemini:gemini-2.5-flash", ...}
```

### Serverless limitations (stated in the console)

- Vercel functions get a read-only filesystem except `/tmp`, and each instance
  has its own `/tmp`. SQLite therefore lives in `/tmp/support-ops/`: data
  survives while an instance stays warm and is lost on a cold start.
- The queue worker thread is disabled; `POST /jobs/run-due` processes due jobs
  synchronously.
- `POST /evaluate` refuses a full 41-task run because it cannot finish inside
  the function timeout. The API returns `400` with the CLI command; a limited
  run is allowed (`/health` reports `serverless: true`). The console no longer
  embeds an evaluation runner.
- A request that creates a task and a later request that lists tasks can land on
  different instances. Without a shared database, tasks, events and checkpoints
  are per-instance.
- Rebuilds and cold starts are a few seconds slower while Python dependencies
  load.

`/health` reports `"persistence": "ephemeral"` on Vercel while no shared
database is configured, `"shared"` once `SHARED_DATABASE_URL` is set, and
`"local"` on a machine with a writable disk. The console footer repeats the
warning, so a reviewer is never surprised by an earlier request disappearing.
That is the whole mitigation available without an external database: a
serverless function cannot make its own `/tmp` durable.

The console also has **Save a copy** and **Restore a copy** in **Activity**. They
download the fictional records as a JSON file and load them back through the
existing `/admin/export` and `/admin/restore` routes, so a reviewer can keep a
session across a restart even with no database configured. This is a manual
backup, not server-side durability.

### Sharing state across instances

Set `SHARED_DATABASE_URL` to a PostgreSQL URL (Neon, Supabase, RDS, or a local
container) to remove the most visible cross-instance gaps:

- pending approvals, with their signed recovery tokens, are mirrored and listed
  by every instance; a decision on a fresh instance replays the paused workflow
  from that token. An approval that passes its expiry is closed when the list is
  read, so no serverless host needs the admin reconcile loop to keep offering
  only live decisions;
- `Idempotency-Key` claims and completed responses are shared, so a retry does
  not run the workflow (and refund) twice. A running claim blocks a duplicate
  for `SHARED_CLAIM_STALE_SECONDS` (120s by default), after which it can be
  retried in case the first instance died;
- a read-only task snapshot (30-day retention) with the task, approval and
  execution events is mirrored after each run, so `GET /tasks/{id}`,
  `GET /tasks`, and `GET /tasks/{id}/history` work on an instance that never saw
  the task. The history response is marked `"source": "shared_snapshot"`; case
  notes and refund rows are not part of the snapshot;
- the per-client rate-limit counter is shared, so replicas enforce one
  `RATE_LIMIT_PER_MINUTE` budget. This costs one Postgres write per request; if
  Postgres is unreachable the in-process bucket is used instead, so the limit
  never fails open because the ledger blipped;
- **LangGraph checkpoints are stored in the same Postgres**, so a workflow paused
  on one instance resumes on any other instance that can reach the ledger. With
  no `SHARED_DATABASE_URL` set, checkpoints stay in the local SQLite file
  (instance-local, as before).

Install the extra and add the variable in Vercel:

```bash
pip install -e "./backend[shared]"
vercel env add SHARED_DATABASE_URL production
```

`/health` reports `"shared_store": true`. The ledger is deliberately narrow:
the authoritative task row and LangGraph checkpoints still live on the instance,
and the snapshot is a display/recovery copy updated after each run. Refund
execution for an approval created elsewhere happens when the console replays the
signed token. For checkpoints and every intermediate step, use section 3 or 4
with a persistent SQLite volume and set `VITE_API_BASE` in the frontend build to
the API origin.

## 3. Docker (durable, single host)

```bash
npm --prefix frontend install && npm --prefix frontend run build
docker compose up --build
# console → http://localhost:3000
# API     → http://localhost:8000/docs
```

docker-compose.yml runs the API with a named volume for `var/` and serves the
built console through nginx, which proxies `/api` to the API container.

### Shared ledger without an external account

The same image already contains `psycopg`. To exercise the shared ledger with no
external database, run the local override:

```bash
docker compose -f docker-compose.yml -f docker-compose.shared.yml up --build
```

This starts a `postgres:16-alpine` service and points the API at it, so two API
containers (or a restart) share approvals, idempotency, task snapshots and rate
limits. The default `docker compose up` is unchanged and stays SQLite-only.

API only:

```bash
docker build -t support-ops-api ./backend
docker run -p 8000:8000 \
  -e LLM_PROVIDER=auto \
  -e GEMINI_API_KEY="$GEMINI_API_KEY" \
  -v "$PWD/var:/app/var" \
  support-ops-api
```

`docker-compose.yml` runs the API with a named volume for `var/` and serves the
built console through nginx, which proxies `/api` to the API container.

## 4. Split: API on Render, console on any static host

`render.yaml` deploys the API as a Docker web service with `/health` as the
health check. Set `GEMINI_API_KEY` in the Render dashboard.

> Render free web services have ephemeral disk. Add a persistent disk for durable
> approvals, memory and checkpoints; the project uses SQLite only.

Point the console at it at build time:

```bash
VITE_API_BASE="https://your-api.onrender.com" npm --prefix frontend run build
```

Because the console and API are then on different origins, allow it explicitly:

```bash
CORS_ALLOW_ORIGINS="https://your-console.example.com"
```

## 5. Local development

```bash
make api            # FastAPI on :8000
make web            # Vite dev server on :5173, proxies /api to :8000
```

The Vite dev server proxy is why there are no CORS surprises locally.

## 6. Smoke test after deployment

```bash
curl -s https://your-host/api/health
# {"status":"ok","provider":"gemini:gemini-2.5-flash", ...}

curl -s https://your-host/api/tasks \
  -H 'content-type: application/json' \
  -d '{"user_id":"cust_001","message":"Please refund ₹500 for invoice INV-1001 because I was double charged."}'
# status=waiting_for_approval, approval object present, no refund row
```

A high-value refund must pause. If it completes immediately, the deployment is
using code or configuration that bypasses the approval gate; stop and inspect
`REFUND_AUTO_APPROVAL_LIMIT_INR` and the tool-layer checks.

## 7. Optional API-key auth with roles

Set `API_KEY` (admin) and/or `API_KEYS` on the API, then paste a key into the
console's **Key** control at runtime. Nothing is baked into the static bundle.
`API_KEYS` is comma-separated; each entry is either a bare key (admin) or
`key:role` where role is `admin`, `reviewer`, or `operator`:

```dotenv
API_KEY=replace-with-a-long-random-admin-key
API_KEYS=review-key-1:reviewer,ops-key-1:operator
RATE_LIMIT_PER_MINUTE=180
MAX_REQUEST_BYTES=1000000
```

All non-health routes then require `X-API-Key`. Approval decisions require
`admin` or `reviewer`; memory/job writes require `admin` or `operator`; memory
deletion, `/metrics`, `/admin/*`, and `/evaluate` require `admin`. CORS
preflight requests are exempt because they never carry the key.

This is a shared-key scheme, not a user identity system: any holder of a
reviewer key can decide any approval. Put the console behind real auth before
using it with non-synthetic data. The rate limiter is shared through SQLite
across local worker processes and through the shared ledger across instances;
serverless instances with separate files still need an edge limit.

Leave all keys empty for the public demo. The console then shows a banner
saying identity headers scope data but do not authenticate anyone.
