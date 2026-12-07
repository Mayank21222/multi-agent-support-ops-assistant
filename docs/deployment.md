# Deploying the Streamlit console

There are two supported deployments. Both use the same code and the same
FastAPI service; they differ only in where the API runs.

| Mode | Use when | Persistence |
|---|---|---|
| **Embedded** (`SUPPORT_OPS_MODE=embedded`) | One Streamlit Community Cloud app, demo | Temporary container storage; resets on restart |
| **Split API** (`SUPPORT_OPS_MODE=api`) | API on Render/Railway/Fly/VM, UI on Streamlit Cloud | Depends on the API host's disk/database |

The UI never reimplements routing, approvals or queue logic. Even embedded mode
starts the real FastAPI app and talks to it over HTTP.

## 1. Free-tier Gemini key

1. Open <https://aistudio.google.com/apikey> and create a free API key.
2. Never commit it. Locally put it in `.env` (gitignored):

   ```dotenv
   LLM_PROVIDER=auto
   GEMINI_API_KEY=your-key
   GEMINI_MODEL=gemini-2.5-flash
   ```

3. Verify without spending money:

   ```bash
   .venv/bin/python -m support_ops.demo --provider gemini
   ```

`auto` tries Gemini first when a key is present, then a local Ollama model,
then the clearly-labelled deterministic baseline. The provider actually used is
stored on every task and printed in `/health`, the UI sidebar and evaluation
reports. A Gemini failure in `auto` is recorded as
`gemini:<model>+rulebased-fallback`; it is never hidden.

Free-tier quotas and model availability can change. If Gemini returns HTTP 429,
the provider raises `gemini_rate_limit` and `auto` falls back. The project has
no paid-API path.

## 2. Streamlit Community Cloud (single app, embedded mode)

This is the fastest way to publish a clickable demo.

1. Push this repository to GitHub. Do **not** push `.env` or
   `.streamlit/secrets.toml`; both are gitignored.
2. Go to <https://share.streamlit.io> → **Create app** → **Deploy a public app
   from GitHub**.
3. Select the repository, branch, and set:

   ```text
   Main file path: src/support_ops/ui/streamlit_app.py
   ```

4. Open **Advanced settings → Secrets** and paste:

   ```toml
   SUPPORT_OPS_MODE = "embedded"
   LLM_PROVIDER = "auto"
   GEMINI_API_KEY = "your-free-tier-key"
   GEMINI_MODEL = "gemini-2.5-flash"
   ```

5. Deploy. On first load the app starts the FastAPI service on
   `127.0.0.1:8000` inside the Streamlit container, waits for `/health`, then
   renders the console. The first paint can take a few seconds.

`requirements.txt` contains `-e .`, so the cloud builder installs the project
and its runtime dependencies. No paid package is required.

### Embedded-mode limitations (stated in the UI)

- SQLite lives in the container. A redeploy or host restart clears tasks,
  approvals, memory and queue history.
- The app is a single-process demo. It is not multi-tenant and has no auth.
- Streamlit Cloud may sleep idle apps; the first request after sleep is slower.
- Do not use this mode for real refunds or real customer data.

## 3. Split API deployment (durable path)

Host the API separately, then point Streamlit Cloud at it.

### API on Render

`render.yaml` is included. Create a Render Blueprint from the repository, set
`GEMINI_API_KEY` in the dashboard, and wait for `/health` to report `ok`.

> Render free web services have ephemeral disk. Add a persistent disk or move
> repositories to PostgreSQL for durable approvals/checkpoints. The Postgres
> checkpointer adapter exists; the business tables are SQLite in this project.

### API on any Docker host

```bash
docker build -t support-ops-api .
docker run -p 8000:8000 \
  -e LLM_PROVIDER=auto \
  -e GEMINI_API_KEY="$GEMINI_API_KEY" \
  -v "$PWD/var:/app/var" \
  support-ops-api
```

### UI on Streamlit Cloud, API elsewhere

Set the main file as above, then use these secrets:

```toml
SUPPORT_OPS_MODE = "api"
API_BASE_URL = "https://your-api-host.example.com"
```

No Gemini key is needed in the UI when the API owns the model call.

## 4. Local deployment commands

```bash
# 1. Split mode: API + UI in two terminals
make api
make ui

# 2. Embedded mode: one process, same as the cloud demo
make ui-embedded

# 3. Everything in Docker
docker compose up --build
```

The UI is then at <http://localhost:8501> and the API docs at
<http://localhost:8000/docs>.

## 5. Smoke test after deployment

```bash
curl -s https://your-host/health
# {"status":"ok","provider":"gemini:gemini-2.5-flash", ...}

curl -s https://your-host/tasks \
  -H 'content-type: application/json' \
  -d '{"user_id":"cust_001","message":"Please refund ₹500 for invoice INV-1001 because I was double charged."}'
# status=waiting_for_approval, approval object present, no refund row
```

A high-value refund must pause. If it completes immediately, the deployment is
using code or configuration that bypasses the approval gate; stop and inspect
`REFUND_AUTO_APPROVAL_LIMIT_INR` and the tool-layer checks.
