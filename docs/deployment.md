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
vercel env add ACCOUNT_SECRET production    # long random value; keeps sign-ins valid
vercel --prod
```

`ACCOUNT_SECRET` signs in-app account sessions. Without it the API generates a
per-process secret, so every cold start signs everyone out (annoying, never
unsafe). Generate one with `python -c "import secrets;print(secrets.token_urlsafe(48))"`.
It is a signing secret, not an account or a paid key.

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
`"local"` on a machine with a writable disk. The console footer uses the same
value to warn that the public demo may forget earlier requests.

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
reviewer key can decide any approval. The rate limiter is shared through SQLite
across local worker processes and through the shared ledger across instances;
serverless instances with separate files still need an edge limit.

Leave all keys empty for the public demo.

## 8. In-app accounts (sign-in without a provider)

Accounts are on by default and need no external identity service: the console's
**Sign in** control creates an email + password account, the API stores only a
salted scrypt hash, and a signed token (valid for `ACCOUNT_SESSION_HOURS`, 12 by
default) carries the session. Set `ACCOUNT_SECRET` so tokens survive a restart
too. `ACCOUNTS_ENABLED=false` removes the feature.

Each account claims one synthetic customer profile, and the profiles are
single-claim: after `cust_001` is linked to an account, a second sign-up cannot
choose it. When it is signed in, the account:

- can only create requests for its own customer (any other `user_id` is 403);
- sees only its own tasks and approvals, even if it sends `X-User-Id`;
- cannot open another customer's task by id (404, not 403, so ids do not leak);
- gets its role from the account row, not from a shared API key.

The guest demo stays open so a reviewer can evaluate the workflow without an
account. That is a deliberate trade-off for a public demo, not an auth system
for real customer data: guest mode is unauthenticated, and anyone can claim one
of the four sample customers. Use the API-key mode (section 7) with real accounts
in front of the console for anything beyond synthetic data.

```bash
vercel env add ACCOUNT_SECRET production
vercel env add ACCOUNT_SESSION_HOURS production   # optional, 12
```
