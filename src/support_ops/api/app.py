"""FastAPI application exposing tasks, approvals, memory, jobs and evaluation.

Business logic lives in ``Runtime``; routes only validate input, call the
runtime and translate domain errors to HTTP status codes.
"""

from __future__ import annotations

import hmac
from contextlib import asynccontextmanager
from typing import Any, Literal

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

from ..config import Settings, get_settings
from ..observability import get_logger
from ..runtime import ConflictError, NotFoundError, Runtime, RuntimeWorkflowError
from ..schemas import (
    ApprovalDecisionRequest,
    ApprovalRecord,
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

    configured_keys = []
    if _settings.api_key.strip():
        configured_keys.append(_settings.api_key.strip())
    for part in (_settings.api_keys or "").split(","):
        part = part.strip()
        if part:
            configured_keys.append(part)
    configured_keys = list(dict.fromkeys(configured_keys))

    @app.middleware("http")
    async def _api_key_guard(request: Request, call_next):
        public_paths = {"/health", "/docs", "/redoc", "/openapi.json"}
        # Browser preflight requests never carry the API key.
        if configured_keys and request.method != "OPTIONS" and request.url.path not in public_paths:
            supplied = request.headers.get("x-api-key", "")
            supplied_bytes = supplied.encode("utf-8")
            if not any(
                hmac.compare_digest(supplied_bytes, key.encode("utf-8")) for key in configured_keys
            ):
                from fastapi.responses import JSONResponse

                return JSONResponse(status_code=401, content={"detail": "Invalid or missing API key"})
        return await call_next(request)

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

    @app.get("/health", response_model=HealthResponse)
    def health(rt: Runtime = Depends(get_runtime)) -> HealthResponse:
        return HealthResponse(**rt.health())

    # ------------------------------------------------------------------ tasks
    @app.post("/tasks", response_model=TaskView)
    def create_task(payload: TaskCreateRequest, rt: Runtime = Depends(get_runtime)) -> TaskView:
        return rt.run_task(
            user_id=payload.user_id,
            message=payload.message,
            case_id=payload.case_id,
            thread_id=payload.thread_id,
        )

    @app.get("/tasks", response_model=list[TaskRecord])
    def list_tasks(
        limit: int = Query(default=50, ge=1, le=200),
        user_id: str | None = Query(default=None, max_length=64),
        rt: Runtime = Depends(get_runtime),
    ) -> list[TaskRecord]:
        return rt.list_tasks(limit=limit, user_id=user_id)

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
    def pending_approvals(rt: Runtime = Depends(get_runtime)) -> list[ApprovalRecord]:
        return rt.pending_approvals()

    @app.get("/approvals", response_model=list[ApprovalRecord])
    def list_approvals(
        status: Literal["pending", "approved", "rejected"] | None = Query(default=None),
        rt: Runtime = Depends(get_runtime),
    ) -> list[ApprovalRecord]:
        return rt.list_approvals(ApprovalStatus(status) if status else None)

    @app.post("/approvals/{approval_id}/decision", response_model=TaskView)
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

    # ----------------------------------------------------------------- memory
    @app.get("/memory/{user_id}", response_model=list[MemoryFact])
    def get_memory(
        user_id: str,
        case_id: str | None = Query(default=None),
        all_scopes: bool = Query(default=True),
        rt: Runtime = Depends(get_runtime),
    ) -> list[MemoryFact]:
        return rt.recall(user_id, case_id=case_id, all_scopes=all_scopes)

    @app.post("/memory/{user_id}", response_model=MemoryFact)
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

    @app.delete("/memory/{user_id}")
    def delete_memory(
        user_id: str,
        case_id: str | None = Query(default=None),
        rt: Runtime = Depends(get_runtime),
    ) -> dict[str, Any]:
        deleted = rt.clear_memory(user_id, case_id)
        return {"user_id": user_id, "case_id": case_id, "deleted": deleted}

    # ------------------------------------------------------------------- jobs
    @app.post("/jobs", response_model=JobCreateResponse)
    def create_job(payload: JobCreateRequest, rt: Runtime = Depends(get_runtime)) -> JobCreateResponse:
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
        include_history: bool = Query(default=False),
        rt: Runtime = Depends(get_runtime),
    ) -> list[JobRecord]:
        return rt.list_jobs(status=status, limit=limit, include_history=include_history)

    @app.get("/jobs/{job_id}", response_model=JobRecord)
    def get_job(job_id: str, rt: Runtime = Depends(get_runtime)) -> JobRecord:
        job = rt.get_job(job_id)
        if job is None:
            raise NotFoundError(job_id)
        return job

    @app.post("/jobs/run-due")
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

    # ------------------------------------------------------------- evaluation
    @app.post("/evaluate", response_model=EvaluationSummary)
    def evaluate(
        payload: EvaluationRequest, rt: Runtime = Depends(get_runtime)
    ) -> EvaluationSummary:
        from ..evaluation.runner import run_evaluation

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
                    "the CLI: `python -m support_ops.evaluation.runner --provider <name>`."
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
