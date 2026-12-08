# Support Ops backend

FastAPI + LangGraph service for the Multi-Agent Support and Operations
Assistant. It owns the workflow, approvals, memory, queue and evaluation; the
React console in `../frontend` is a thin HTTP client.

```text
app/
  main.py        FastAPI app (create_app) and routes
  runtime.py     composition root: DB, memory, provider, graph, queue
  graph/         supervisor, billing/technical workers, approval gate
  queue/         durable SQLite job queue + Celery adapter
  evaluation/    fixed dataset and reproducible runner
  schemas.py     Pydantic contracts shared with the API and console
  config.py      environment-driven settings
```

## Run

From the repository root:

```bash
make api      # uvicorn app.main:create_app --factory --port 8000
make test     # pytest (backend/tests)
```

Or standalone from this directory:

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
.venv/bin/python -m uvicorn app.main:create_app --factory --port 8000
```

Copy `.env.example` to `.env` here (or keep a repository-root `.env`; both are
read). All customer, invoice and refund data is synthetic.
