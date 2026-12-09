"""FastAPI application exposing tasks, approvals, memory, jobs and evaluation.

Business logic lives in ``Runtime``; routes only validate input, call the
runtime and translate domain errors to HTTP status codes.
"""

from __future__ import annotations

import hmac
import re
import threading
import time
from collections import deque
from contextlib import asynccontextmanager
from typing import Any, Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

from .config import Settings, get_settings
from .observability import get_logger
from .runtime import ConflictError, NotFoundError, Runtime, RuntimeWorkflowError
from .schemas import (
    ApprovalDecisionRequest,
    ApprovalRecord,
    ApprovalReplayRequest,
    ApprovalStatus,
    EvaluationRequest,
    HealthResponse,
    JobRecord,
    MemoryFact,
    TaskCreateRequest,
    TaskRecord,
    TaskView,
)

logger = get_logger(__name__)

# Largest evaluation a single serverless request may run (see the guard below).
SERVERLESS_EVAL_LIMIT = 5


class ContinueTaskRequest(BaseModel):
    message: str = Field(min_length=1, max_length=20000)
    user_id: str = Field(min_length=3, max_length=64, pattern=r"^[a-zA-Z0-9_.-]+$")


class MemoryWriteRequest(BaseModel):
    key: str = Field(min_length=1, max_length=80, pattern=r"^[a-zA-Z0-9_.-]+$")
    value: str = Field(min_length=1, max_length=1000)
    case_id: str | None = None
    category: str = Field(default="general", max_length=40)


class JobCreateRequest(BaseModel):
    idempotency_key: str = Field(min_length=1, max_length=200)
    job_type: str = Field(min_length=1, max_length=80)
    payload: dict[str, Any] = Field(default_factory=dict)
    max_attempts: int | None = Field(default=None, ge=1, le=20)


class JobCreateResponse(BaseModel):
    created: bool
    job: JobRecord


class EvaluationSummary(BaseModel):
    run_id: str
    provider_used: str
    is_llm_evaluation: bool
    dataset_task_count: int
    metrics: dict[str, Any]
    report_paths: dict[str, str]


def create_app(
    settings: Settings | None = None,
    *,
    runtime: Runtime | None = None,
) -> FastAPI:
    state_runtime = runtime

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.runtime = state_runtime or Runtime(settings or get_settings())
        try:
            yield
        finally:
            app.state.runtime.close()

    app = FastAPI(
        title="Multi-Agent Support & Operations Assistant",
        version="0.1.0",
        description=(
            "Supervisor + billing/technical workers with SQLite checkpointing, "
            "human approval interrupts and a durable local job queue. All "
            "refunds and customer records are synthetic."
        ),
        lifespan=lifespan,
    )

    _settings = settings if settings is not None else get_settings()
    # The browser console is served from a different origin (Vite dev server,
    # Vercel static hosting, or a split deployment), so CORS is part of the API
    # contract rather than an afterthought.
    allowed_origins = [
        origin.strip() for origin in (_settings.cors_allow_origins or "*").split(",") if origin.strip()
    ] or ["*"]
    app.add_middleware(
        CORSMiddleware,
        allow_origins=allowed_origins,
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["*"],
        max_age=600,
    )

    # ``API_KEY`` is an admin key. ``API_KEYS`` accepts "key" (admin) or
    # "key:reviewer" / "key:operator" for least-privilege deployments.
    key_roles: dict[str, str] = {}
    if _settings.api_key.strip():
        key_roles.setdefault(_settings.api_key.strip(), "admin")
    for part in (_settings.api_keys or "").split(","):
        part = part.strip()
        if not part:
            continue
        key, _, role = part.partition(":")
        key = key.strip()
        role = (role or "admin").strip().lower()
        if role not in {"admin", "reviewer", "operator"}:
            role = "operator"
        if key:
            key_roles.setdefault(key, role)
    auth_enabled = bool(key_roles)

    # Small in-process token bucket. One instance is protected; a multi-replica
    # deployment should also rate-limit at the edge (the docs say so).
    rate_hits: dict[str, deque[float]] = {}
    rate_lock = threading.Lock()

    def _rate_limited(client: str) -> bool:
        limit = int(_settings.rate_limit_per_minute)
        if limit <= 0:
            return False
        now = time.monotonic()
        with rate_lock:
            bucket = rate_hits.setdefault(client, deque())
            while bucket and now - bucket[0] > 60.0:
                bucket.popleft()
            if len(bucket) >= limit:
                return True
            bucket.append(now)
            if len(rate_hits) > 4096:
                # Bound memory on a busy public demo; drop the least recent.
                for key in list(rate_hits)[:1024]:
                    rate_hits.pop(key, None)
        return False

    @app.middleware("http")
    async def _guard(request: Request, call_next):
        from fastapi.responses import JSONResponse

        public_paths = {"/health", "/docs", "/redoc", "/openapi.json"}
        # Browser preflight requests never carry credentials or a body.
        if request.method == "OPTIONS":
            return await call_next(request)

        if auth_enabled and request.url.path not in public_paths:
            supplied = request.headers.get("x-api-key", "")
            supplied_bytes = supplied.encode("utf-8")
            role = None
            for key, key_role in key_roles.items():
                if hmac.compare_digest(supplied_bytes, key.encode("utf-8")):
                    role = key_role
                    break
            if role is None:
                return JSONResponse(status_code=401, content={"detail": "Invalid or missing API key"})
            request.state.api_role = role
        else:
            # No keys configured: local demo mode. The role is recorded but not
            # a security boundary; identity headers only scope data.
            request.state.api_role = "admin"

        length = request.headers.get("content-length")
        if length:
            try:
                if int(length) > _settings.max_request_bytes:
                    return JSONResponse(
                        status_code=413,
                        content={"detail": "Request body is too large."},
                    )
            except ValueError:
                return JSONResponse(status_code=400, content={"detail": "Invalid Content-Length."})

        client = request.client.host if request.client else "anonymous"
        # With a shared ledger configured the budget is global. If Postgres is
        # unreachable, fall back to the local bucket rather than failing open.
        shared = getattr(getattr(request.app.state, "runtime", None), "shared", None)
        verdict = (
            shared.hit_rate_limit(client, limit=int(_settings.rate_limit_per_minute))
            if shared is not None
            else None
        )
        if verdict is None:
            verdict = _rate_limited(client)
        if verdict:
            return JSONResponse(
                status_code=429,
                content={"detail": "Too many requests; retry shortly."},
                headers={"Retry-After": "60"},
            )
        return await call_next(request)

    def current_role(request: Request) -> str:
        return getattr(request.state, "api_role", "admin")

    def require_roles(*roles: str):
        def _dependency(request: Request) -> str:
            role = current_role(request)
            if role not in roles:
                raise HTTPException(
                    status_code=403,
                    detail=f"This action requires one of: {', '.join(roles)}.",
                )
            return role

        return _dependency

    def identity_user(request: Request) -> str:
        if _settings.allow_identity_headers:
            supplied = (request.headers.get("x-user-id") or "").strip()
            if re.fullmatch(r"[a-zA-Z0-9_.-]{3,64}", supplied):
                return supplied
        return _settings.default_user_id

    def get_runtime(request: Request) -> Runtime:
        rt = getattr(request.app.state, "runtime", None)
        if rt is None:
            raise HTTPException(status_code=503, detail="Runtime is not initialized")
        return rt

    @app.exception_handler(NotFoundError)
    async def _not_found(_: Request, exc: NotFoundError):
        from fastapi.responses import JSONResponse

        return JSONResponse(status_code=404, content={"detail": str(exc)})

    @app.exception_handler(ConflictError)
    async def _conflict(_: Request, exc: ConflictError):
        from fastapi.responses import JSONResponse

        return JSONResponse(status_code=409, content={"detail": str(exc)})

    @app.exception_handler(RuntimeWorkflowError)
    async def _workflow_error(_: Request, exc: RuntimeWorkflowError):
        from fastapi.responses import JSONResponse

        return JSONResponse(status_code=500, content={"detail": str(exc)})

    @app.exception_handler(Exception)
    async def _unhandled(_: Request, exc: Exception):
        logger = get_logger("support_ops")
        logger.exception("Unhandled error: %s", exc)
        return JSONResponse(status_code=500, content={"detail": "Internal server error"})

    @app.get("/health", response_model=HealthResponse)
    def health(rt: Runtime = Depends(get_runtime)) -> HealthResponse:
        return HealthResponse(**rt.health())

    # ------------------------------------------------------------------ tasks
    @app.post("/tasks", response_model=TaskView)
    def create_task(
        payload: TaskCreateRequest,
        request: Request,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
        rt: Runtime = Depends(get_runtime),
    ) -> TaskView:
        return rt.run_task(
            user_id=payload.user_id,
            message=payload.message,
            case_id=payload.case_id,
            thread_id=payload.thread_id,
            idempotency_key=(
                idempotency_key or payload.idempotency_key or ""
            ).strip()
            or None,
        )

    @app.get("/tasks", response_model=list[TaskRecord])
    def list_tasks(
        request: Request,
        limit: int = Query(default=50, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
        user_id: str | None = Query(default=None, max_length=64),
        status: str | None = Query(default=None, max_length=40),
        rt: Runtime = Depends(get_runtime),
    ) -> list[TaskRecord]:
        # An explicit X-User-Id scopes the list without hiding everything behind
        # an account system; admins can still pass ?user_id explicitly.
        if user_id is None and request.headers.get("x-user-id"):
            user_id = identity_user(request)
        return rt.list_tasks(
            limit=limit, user_id=user_id, offset=offset, status=status
        )

    @app.get("/tasks/{task_id}", response_model=TaskView)
    def get_task(task_id: str, rt: Runtime = Depends(get_runtime)) -> TaskView:
        return rt.get_task(task_id)

    @app.get("/tasks/{task_id}/history")
    def get_task_history(task_id: str, rt: Runtime = Depends(get_runtime)) -> dict[str, Any]:
        return rt.get_history(task_id)

    @app.post("/tasks/{task_id}/continue", response_model=TaskView)
    def continue_task(
        task_id: str, payload: ContinueTaskRequest, rt: Runtime = Depends(get_runtime)
    ) -> TaskView:
        task = rt.get_task(task_id)
        if payload.user_id != task.user_id:
            raise HTTPException(status_code=403, detail="Task belongs to a different user")
        return rt.run_task(
            user_id=payload.user_id,
            message=payload.message,
            thread_id=task.thread_id,
        )

    # -------------------------------------------------------------- approvals
    @app.get("/approvals/pending", response_model=list[ApprovalRecord])
    def pending_approvals(
        user_id: str | None = Query(default=None, max_length=64),
        limit: int = Query(default=100, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
        rt: Runtime = Depends(get_runtime),
    ) -> list[ApprovalRecord]:
        return rt.list_approvals(
            ApprovalStatus.PENDING, user_id=user_id, limit=limit, offset=offset
        )

    @app.get("/approvals", response_model=list[ApprovalRecord])
    def list_approvals(
        status: Literal["pending", "approved", "rejected"] | None = Query(default=None),
        user_id: str | None = Query(default=None, max_length=64),
        limit: int = Query(default=100, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
        rt: Runtime = Depends(get_runtime),
    ) -> list[ApprovalRecord]:
        return rt.list_approvals(
            ApprovalStatus(status) if status else None,
            user_id=user_id,
            limit=limit,
            offset=offset,
        )

    @app.post(
        "/approvals/{approval_id}/decision",
        response_model=TaskView,
        dependencies=[Depends(require_roles("admin", "reviewer"))],
    )
    def decide_approval(
        approval_id: str,
        payload: ApprovalDecisionRequest,
        rt: Runtime = Depends(get_runtime),
    ) -> TaskView:
        return rt.decide_approval(
            approval_id,
            approve=payload.decision == "approve",
            decided_by=payload.decided_by,
            note=payload.note,
        )

    @app.post(
        "/approvals/replay-decision",
        response_model=TaskView,
        dependencies=[Depends(require_roles("admin", "reviewer"))],
    )
    def replay_approval(
        payload: ApprovalReplayRequest,
        rt: Runtime = Depends(get_runtime),
    ) -> TaskView:
        # Serverless recovery path: the signed token lets a fresh instance
        # rebuild the paused workflow, then the normal review gate executes.
        return rt.replay_approval(
            payload.token,
            approve=payload.decision == "approve",
            decided_by=payload.decided_by,
            note=payload.note,
        )

    # ----------------------------------------------------------------- memory
    @app.get("/memory/{user_id}", response_model=list[MemoryFact])
    def get_memory(
        user_id: str,
        case_id: str | None = Query(default=None),
        all_scopes: bool = Query(default=True),
        rt: Runtime = Depends(get_runtime),
    ) -> list[MemoryFact]:
        return rt.recall(user_id, case_id=case_id, all_scopes=all_scopes)

    @app.post(
        "/memory/{user_id}",
        response_model=MemoryFact,
        dependencies=[Depends(require_roles("admin", "operator"))],
    )
    def write_memory(
        user_id: str, payload: MemoryWriteRequest, rt: Runtime = Depends(get_runtime)
    ) -> MemoryFact:
        return rt.remember(
            user_id,
            payload.key,
            payload.value,
            case_id=payload.case_id,
            category=payload.category,
        )

    @app.delete(
        "/memory/{user_id}",
        dependencies=[Depends(require_roles("admin"))],
    )
    def delete_memory(
        user_id: str,
        case_id: str | None = Query(default=None),
        rt: Runtime = Depends(get_runtime),
    ) -> dict[str, Any]:
        deleted = rt.clear_memory(user_id, case_id)
        return {"user_id": user_id, "case_id": case_id, "deleted": deleted}

    # ------------------------------------------------------------------- jobs
    @app.post(
        "/jobs",
        response_model=JobCreateResponse,
        dependencies=[Depends(require_roles("admin", "operator"))],
    )
    def create_job(payload: JobCreateRequest, rt: Runtime = Depends(get_runtime)) -> JobCreateResponse:
        allowed = _settings.allowed_job_types
        # Only enqueue handlers this deployment actually registers. A typo would
        # otherwise sit in the queue until it dead-letters as "no handler".
        handler_types = set(rt.job_worker.handlers) if rt.job_worker else set(allowed)
        if payload.job_type not in (allowed & handler_types):
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Unknown job type {payload.job_type!r}. "
                    f"Allowed: {', '.join(sorted(handler_types)) or '(none)'}."
                ),
            )
        job, created = rt.enqueue_job(
            idempotency_key=payload.idempotency_key,
            job_type=payload.job_type,
            payload=payload.payload,
            max_attempts=payload.max_attempts,
        )
        return JobCreateResponse(created=created, job=job)

    @app.get("/jobs", response_model=list[JobRecord])
    def list_jobs(
        status: str | None = Query(default=None),
        limit: int = Query(default=50, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
        include_history: bool = Query(default=False),
        rt: Runtime = Depends(get_runtime),
    ) -> list[JobRecord]:
        return rt.list_jobs(
            status=status, limit=limit, include_history=include_history, offset=offset
        )

    @app.get("/jobs/{job_id}", response_model=JobRecord)
    def get_job(job_id: str, rt: Runtime = Depends(get_runtime)) -> JobRecord:
        job = rt.get_job(job_id)
        if job is None:
            raise NotFoundError(job_id)
        return job

    @app.post(
        "/jobs/run-due",
        dependencies=[Depends(require_roles("admin", "operator"))],
    )
    def run_due_jobs(rt: Runtime = Depends(get_runtime)) -> dict[str, Any]:
        runs = rt.run_due_jobs()
        return {
            "processed": len(runs),
            "runs": [
                {
                    "job_id": run.job.job_id,
                    "job_type": run.job.job_type,
                    "attempt": run.attempt_number,
                    "status": run.job.status,
                    "error": run.error,
                }
                for run in runs
            ],
        }

    # --------------------------------------------------------------- ops
    @app.get("/metrics", dependencies=[Depends(require_roles("admin"))])
    def metrics(rt: Runtime = Depends(get_runtime)) -> dict[str, Any]:
        return rt.metrics()

    @app.post("/admin/reconcile", dependencies=[Depends(require_roles("admin"))])
    def reconcile(rt: Runtime = Depends(get_runtime)) -> dict[str, Any]:
        return rt.reconcile()

    @app.delete(
        "/admin/users/{user_id}/data",
        dependencies=[Depends(require_roles("admin"))],
    )
    def purge_user_data(user_id: str, rt: Runtime = Depends(get_runtime)) -> dict[str, Any]:
        return {"user_id": user_id, "deleted": rt.purge_user_data(user_id)}

    @app.get(
        "/admin/export",
        dependencies=[Depends(require_roles("admin"))],
    )
    def export_snapshot(rt: Runtime = Depends(get_runtime)) -> dict[str, Any]:
        """Download a JSON snapshot of all business tables (backup/restore)."""
        return rt.export_snapshot()

    class _RestoreRequest(BaseModel):
        snapshot: dict[str, Any]

    @app.post(
        "/admin/restore",
        dependencies=[Depends(require_roles("admin"))],
    )
    def restore_snapshot(
        payload: _RestoreRequest, rt: Runtime = Depends(get_runtime)
    ) -> dict[str, Any]:
        return {"restored": rt.import_snapshot(payload.snapshot)}

    @app.get(
        "/admin/audit",
        dependencies=[Depends(require_roles("admin"))],
    )
    def list_audit(
        limit: int = Query(default=100, ge=1, le=500),
        offset: int = Query(default=0, ge=0),
        rt: Runtime = Depends(get_runtime),
    ) -> list[dict[str, Any]]:
        return rt.db.list_audit(limit=limit, offset=offset)

    # ------------------------------------------------------------- evaluation
    @app.post(
        "/evaluate",
        response_model=EvaluationSummary,
        dependencies=[Depends(require_roles("admin"))],
    )
    def evaluate(
        payload: EvaluationRequest, rt: Runtime = Depends(get_runtime)
    ) -> EvaluationSummary:
        from .evaluation.runner import run_evaluation

        # Reject an unavailable provider first: telling someone to shorten a run
        # they cannot start at all (for example Ollama on a hosted deployment)
        # would send them down the wrong path.
        provider = (
            rt.provider.name.split(":")[0].replace("+rulebased-fallback", "")
            if payload.provider == "current"
            else payload.provider
        )
        available = rt.available_eval_providers()
        if provider not in available:
            hint = ""
            if provider == "ollama" and rt.settings.serverless:
                hint = (
                    " Ollama serves models from a local machine (localhost:11434) and a"
                    " hosted deployment cannot reach it. Run the suite locally instead."
                )
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Provider '{provider}' is not available here. "
                    f"Available providers: {', '.join(available)}.{hint}"
                ),
            )

        # A full suite issues ~41 model calls and takes minutes. Serverless
        # platforms cap a request at tens of seconds, so fail clearly instead of
        # being killed mid-run with an opaque 504.
        if rt.settings.serverless and (payload.limit is None or payload.limit > SERVERLESS_EVAL_LIMIT):
            raise HTTPException(
                status_code=400,
                detail=(
                    "This deployment is serverless, where a request cannot run the full suite. "
                    f"Pass limit<={SERVERLESS_EVAL_LIMIT} here, or run the full evaluation from "
                    "the CLI: `python -m app.evaluation.runner --provider <name>`."
                ),
            )

        # "current" was resolved above to the provider this process actually
        # selected, which is not necessarily the configured value
        # (LLM_PROVIDER=auto resolves at startup and may have degraded to the
        # rule-based fallback).
        report = run_evaluation(
            provider_name=provider,
            limit=payload.limit,
            base_settings=rt.settings,
        )
        return EvaluationSummary(
            run_id=report["run_id"],
            provider_used=report["provider_used"],
            is_llm_evaluation=report["is_llm_evaluation"],
            dataset_task_count=report["dataset"]["task_count"],
            metrics=report["metrics"],
            report_paths=report["report_paths"],
        )

    logger.info("FastAPI application configured")
    return app
