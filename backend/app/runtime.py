"""Application runtime: dependencies, persistence, graph invocation and API helpers."""

from __future__ import annotations

import sqlite3
import threading
import time
import traceback
from typing import Any
from uuid import uuid4

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.types import Command

from .config import Settings, get_settings
from .db import Database
from .graph.build import build_graph
from .graph.nodes import GraphDeps
from .graph.state import initial_state
from .memory import MemoryService
from .observability import configure_logging, get_logger
from .provider import (
    FallbackProvider,
    LLMProvider,
    RuleBasedProvider,
    build_provider,
    ollama_available,
)
from .queue.handlers import demo_handlers
from .queue.local import LocalJobWorker, SQLiteJobQueue
from .schemas import (
    ApprovalRecord,
    ApprovalStatus,
    JobRecord,
    MemoryFact,
    TaskCreateRequest,
    TaskRecord,
    TaskStatus,
    TaskView,
)
from .tools import Toolbox
from .utils import mask_sensitive, utcnow_iso

logger = get_logger(__name__)


class NotFoundError(Exception):
    pass


class ConflictError(Exception):
    pass


class RuntimeWorkflowError(Exception):
    pass


class Runtime:
    def __init__(
        self,
        settings: Settings | None = None,
        *,
        provider: LLMProvider | None = None,
        start_worker: bool | None = None,
        toolbox: Toolbox | None = None,
    ):
        self.settings = settings or get_settings()
        configure_logging(self.settings)
        self.settings.ensure_directories()
        self.db = Database(self.settings.database_file)
        self.memory = MemoryService(self.db, self.settings)

        selected = provider or build_provider(self.settings)
        if self.settings.llm_provider == "auto" and selected.name.startswith(
            ("ollama", "gemini")
        ):
            selected = FallbackProvider(selected, RuleBasedProvider())
        self.provider = selected
        self.toolbox = toolbox or Toolbox(self.db, self.settings)
        self.checkpointer, self._checkpoint_close = self._build_checkpointer()
        self.deps = GraphDeps(
            db=self.db,
            settings=self.settings,
            provider=self.provider,
            toolbox=self.toolbox,
            memory=self.memory,
        )
        self.graph = build_graph(self.deps, checkpointer=self.checkpointer)
        self._graph_lock = threading.RLock()
        self._provider_health_cache: tuple[float, bool] | None = None
        self._eval_providers_cache: tuple[float, list[str]] | None = None

        if self.settings.queue_backend == "celery":
            from .queue.celery_adapter import CeleryJobQueue

            self.queue = CeleryJobQueue(self.db, self.settings)
        else:
            self.queue = SQLiteJobQueue(self.db, self.settings)
        self.job_worker = LocalJobWorker(
            self.queue, demo_handlers(), self.settings
        ) if isinstance(self.queue, SQLiteJobQueue) else None
        self._worker_thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        should_start = (
            self.settings.queue_start_worker if start_worker is None else start_worker
        )
        if should_start and self.job_worker is not None:
            self._start_worker()

    # --------------------------------------------------------------- lifecycle
    def _build_checkpointer(self):
        if self.settings.checkpoint_backend == "postgres":
            try:
                from langgraph.checkpoint.postgres import PostgresSaver
            except ImportError as exc:  # pragma: no cover - optional dependency
                raise RuntimeError(
                    'CHECKPOINT_BACKEND=postgres requires: pip install -e ".[postgres]"'
                ) from exc
            manager = PostgresSaver.from_conn_string(self.settings.postgres_checkpoint_url)
            saver = manager.__enter__()
            saver.setup()
            return saver, manager.__exit__
        conn = sqlite3.connect(
            str(self.settings.checkpoint_file), check_same_thread=False
        )
        saver = SqliteSaver(conn)
        saver.setup()
        return saver, conn.close

    def _start_worker(self) -> None:
        assert self.job_worker is not None
        self._worker_thread = threading.Thread(
            target=self.job_worker.run_forever,
            args=(self._stop_event,),
            name="support-ops-job-worker",
            daemon=True,
        )
        self._worker_thread.start()

    def close(self) -> None:
        self._stop_event.set()
        if self._worker_thread and self._worker_thread.is_alive():
            self._worker_thread.join(timeout=2)
        close = getattr(self.provider, "close", None)
        if callable(close):
            close()
        try:
            self._checkpoint_close()
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------------ tasks
    def run_task(
        self,
        *,
        user_id: str,
        message: str,
        case_id: str | None = None,
        thread_id: str | None = None,
    ) -> TaskView:
        request = TaskCreateRequest(user_id=user_id, message=message, case_id=case_id, thread_id=thread_id)
        if request.thread_id:
            return self._continue_task(request)
        return self._new_task(request)

    def _new_task(self, request: TaskCreateRequest) -> TaskView:
        task_id = f"task_{uuid4().hex[:16]}"
        trace_id = f"tr_{uuid4().hex[:16]}"
        thread_id = task_id
        case_id = request.case_id or f"case_{task_id[-10:]}"
        now = utcnow_iso()
        self.db.upsert_task(
            task_id=task_id,
            thread_id=thread_id,
            trace_id=trace_id,
            user_id=request.user_id,
            case_id=case_id,
            request=request.message,
            status=TaskStatus.RUNNING.value,
            provider=self.provider.name,
            step_count=0,
            max_steps=self.settings.max_workflow_steps,
            created_at=now,
        )
        self.db.add_event(
            task_id,
            trace_id,
            "task_created",
            {
                "user_id": request.user_id,
                "case_id": case_id,
                "provider": self.provider.name,
                "request_preview": mask_sensitive(request.message, 200),
            },
        )
        state = initial_state(
            task_id=task_id,
            thread_id=thread_id,
            trace_id=trace_id,
            user_id=request.user_id,
            case_id=case_id,
            request=request.message,
            max_steps=self.settings.max_workflow_steps,
            max_clarifications=self.settings.max_clarifications,
            provider=self.provider.name,
            started_at=now,
        )
        with self._graph_lock:
            try:
                self.graph.invoke(
                    state,
                    {"configurable": {"thread_id": thread_id}, "recursion_limit": 80},
                )
            except Exception as exc:  # noqa: BLE001
                return self._record_graph_failure(task_id, thread_id, exc)
            return self._persist_from_checkpoint(task_id, thread_id, event="task_finished")

    def _continue_task(self, request: TaskCreateRequest) -> TaskView:
        task = self.db.find_task_by_thread(request.thread_id or "")
        if task is None:
            raise NotFoundError(f"No task found for thread {request.thread_id!r}")
        if task.status is not TaskStatus.WAITING_FOR_CLARIFICATION:
            raise ConflictError(
                f"Thread {request.thread_id} is {task.status.value}; only a thread waiting "
                "for clarification can be continued."
            )
        if request.user_id != task.user_id:
            raise ConflictError("Thread belongs to a different user.")
        config = {"configurable": {"thread_id": task.thread_id}, "recursion_limit": 80}
        self.db.add_event(
            task.task_id,
            task.trace_id,
            "task_continued",
            {"request_preview": mask_sensitive(request.message, 200)},
        )
        with self._graph_lock:
            try:
                self.graph.invoke({"request": request.message}, config)
            except Exception as exc:  # noqa: BLE001
                return self._record_graph_failure(task.task_id, task.thread_id, exc)
            return self._persist_from_checkpoint(
                task.task_id, task.thread_id, event="task_continued_finished"
            )

    def _record_graph_failure(self, task_id: str, thread_id: str, exc: Exception) -> TaskView:
        task = self.db.get_task(task_id)
        trace_id = task.trace_id if task else ""
        message = mask_sensitive(f"{type(exc).__name__}: {exc}", 400)
        logger.error("Graph invocation failed: %s\n%s", message, traceback.format_exc())
        self.db.add_event(
            task_id,
            trace_id,
            "graph_error",
            {"error": message, "error_type": type(exc).__name__},
        )
        self.db.upsert_task(
            task_id=task_id,
            status=TaskStatus.FAILED.value,
            final_response=(
                "The workflow failed before completing. No unconfirmed action was reported "
                f"as complete. Error category: {type(exc).__name__}."
            ),
            step_count=(task.step_count if task else 0),
        )
        raise RuntimeWorkflowError(message) from exc

    def _persist_from_checkpoint(self, task_id: str, thread_id: str, *, event: str) -> TaskView:
        state = self._state_values(thread_id)
        task = self.db.get_task(task_id)
        if task is None:
            raise NotFoundError(task_id)
        last = (state.get("worker_results") or [None])[-1] if state else None
        status = state.get("status") or task.status.value
        self.db.upsert_task(
            task_id=task_id,
            thread_id=thread_id,
            request=state.get("request", task.request) if state else task.request,
            status=status,
            route=state.get("route") if state else task.route,
            worker=(last or {}).get("worker") or (state.get("active_worker") if state else None),
            final_response=(state.get("final_response") or "") if state else task.final_response,
            clarification_question=(
                state.get("clarification_question") if state else task.clarification_question
            ),
            pending_approval_id=(
                state.get("approval_id")
                if state and status == TaskStatus.WAITING_FOR_APPROVAL.value
                else None
            ),
            provider=(state.get("provider") if state else None) or self.provider.name,
            step_count=int(state.get("step_count", 0)) if state else task.step_count,
            max_steps=int(state.get("max_steps", self.settings.max_workflow_steps))
            if state
            else task.max_steps,
        )
        self.db.add_event(
            task_id,
            task.trace_id,
            event,
            {
                "status": status,
                "route": state.get("route") if state else None,
                "worker": (last or {}).get("worker"),
                "step_count": state.get("step_count") if state else None,
                "approval_id": state.get("approval_id") if state else None,
            },
        )
        return self.get_task_view(task_id, state=state)

    def _state_values(self, thread_id: str) -> dict[str, Any]:
        try:
            snapshot = self.graph.get_state({"configurable": {"thread_id": thread_id}})
            return dict(snapshot.values or {})
        except Exception:  # noqa: BLE001 - no checkpoint yet
            return {}

    def get_task_view(self, task_id: str, state: dict[str, Any] | None = None) -> TaskView:
        task = self.db.get_task(task_id)
        if task is None:
            raise NotFoundError(task_id)
        if state is None:
            state = self._state_values(task.thread_id)
        data = task.model_dump()
        if state:
            data.update(
                {
                    "status": state.get("status", data["status"]),
                    "route": state.get("route", data["route"]),
                    "final_response": state.get("final_response", data["final_response"]),
                    "clarification_question": state.get(
                        "clarification_question", data["clarification_question"]
                    ),
                    "step_count": state.get("step_count", data["step_count"]),
                    "provider": state.get("provider", data["provider"]),
                }
            )
            last = (state.get("worker_results") or [None])[-1]
            if last:
                data["worker"] = last.get("worker", data["worker"])
        approval = None
        if data.get("pending_approval_id"):
            approval = self.db.get_approval(data["pending_approval_id"])
        if approval is None:
            approval = self.db.get_approval_for_task(task_id)
        return TaskView(
            **data,
            worker_results=list((state or {}).get("worker_results", [])),
            execution_log=list((state or {}).get("execution_log", [])),
            approval=approval,
            memory_used=list((state or {}).get("memory_used", [])),
        )

    def get_task(self, task_id: str) -> TaskView:
        return self.get_task_view(task_id)

    def list_tasks(self, limit: int = 50, user_id: str | None = None) -> list[TaskRecord]:
        return self.db.list_tasks(limit=limit, user_id=user_id)

    def get_history(self, task_id: str) -> dict[str, Any]:
        task = self.db.get_task(task_id)
        if task is None:
            raise NotFoundError(task_id)
        state = self._state_values(task.thread_id)
        refunds = [
            refund
            for refund in self.db.list_refunds(task.user_id, limit=200)
            if refund["task_id"] == task_id
        ]
        approval = self.db.get_approval_for_task(task_id)
        return {
            "task": self.get_task_view(task_id, state=state).model_dump(mode="json"),
            "events": self.db.list_events(task_id),
            "execution_log": state.get("execution_log", []),
            "route_history": state.get("route_history", []),
            "worker_results": state.get("worker_results", []),
            "conversation": state.get("conversation", []),
            "approval": approval.model_dump(mode="json") if approval else None,
            "case_notes": self.db.list_case_notes(task.case_id),
            "refunds": refunds,
        }

    # -------------------------------------------------------------- approvals
    def pending_approvals(self) -> list[ApprovalRecord]:
        return self.db.list_approvals(ApprovalStatus.PENDING)

    def list_approvals(self, status: ApprovalStatus | None = None) -> list[ApprovalRecord]:
        return self.db.list_approvals(status)

    def decide_approval(
        self,
        approval_id: str,
        *,
        approve: bool,
        decided_by: str = "reviewer",
        note: str = "",
    ) -> TaskView:
        approval = self.db.get_approval(approval_id)
        if approval is None:
            raise NotFoundError(approval_id)
        if approval.status is not ApprovalStatus.PENDING:
            raise ConflictError(f"Approval is already {approval.status.value}.")
        task = self.db.get_task(approval.task_id)
        if task is None:
            raise NotFoundError(approval.task_id)
        config = {"configurable": {"thread_id": approval.thread_id}, "recursion_limit": 80}
        with self._graph_lock:
            snapshot = self.graph.get_state(config)
            if "approval_gate" not in (snapshot.next or ()):
                raise ConflictError("Workflow is not paused at the approval gate.")
            self.db.add_event(
                task.task_id,
                task.trace_id,
                "approval_decision_submitted",
                {
                    "approval_id": approval_id,
                    "approved": approve,
                    "decided_by": mask_sensitive(decided_by, 80),
                },
            )
            try:
                self.graph.invoke(
                    Command(
                        resume={
                            "approved": approve,
                            "decided_by": decided_by,
                            "note": note,
                        }
                    ),
                    config,
                )
            except Exception as exc:  # noqa: BLE001
                message = mask_sensitive(f"{type(exc).__name__}: {exc}", 400)
                logger.error("Approval resume failed: %s\n%s", message, traceback.format_exc())
                self.db.add_event(
                    task.task_id,
                    task.trace_id,
                    "approval_resume_failed",
                    {"approval_id": approval_id, "error": message},
                )
                raise RuntimeWorkflowError(message) from exc
            return self._persist_from_checkpoint(
                task.task_id, task.thread_id, event="approval_resumed"
            )

    # ----------------------------------------------------------------- memory
    def get_memory(self, user_id: str) -> list[MemoryFact]:
        return self.memory.recall(user_id, all_scopes=True, limit=200)

    def remember(
        self,
        user_id: str,
        key: str,
        value: str,
        *,
        case_id: str | None = None,
        category: str = "general",
        source_task_id: str | None = None,
    ) -> MemoryFact:
        return self.memory.remember(
            user_id,
            key,
            value,
            case_id=case_id,
            category=category,
            source_task_id=source_task_id,
        )

    def recall(
        self,
        user_id: str,
        *,
        query: str | None = None,
        case_id: str | None = None,
        all_scopes: bool = False,
    ) -> list[MemoryFact]:
        return self.memory.recall(
            user_id, query=query, case_id=case_id, all_scopes=all_scopes
        )

    def update_memory(
        self, user_id: str, key: str, value: str, *, case_id: str | None = None
    ) -> MemoryFact | None:
        return self.memory.update_memory(user_id, key, value, case_id=case_id)

    def clear_memory(self, user_id: str, case_id: str | None = None) -> int:
        return self.memory.clear_or_delete_case_memory(user_id, case_id)

    # ------------------------------------------------------------------- jobs
    def enqueue_job(
        self,
        *,
        idempotency_key: str,
        job_type: str,
        payload: dict[str, Any],
        max_attempts: int | None = None,
    ) -> tuple[JobRecord, bool]:
        return self.queue.enqueue(
            idempotency_key=idempotency_key,
            job_type=job_type,
            payload=payload,
            max_attempts=max_attempts,
        )

    def get_job(self, job_id: str) -> JobRecord | None:
        return self.queue.get(job_id)

    def list_jobs(
        self, status: str | None = None, limit: int = 100, include_history: bool = False
    ) -> list[JobRecord]:
        return self.queue.list_jobs(status, limit, include_history)

    def run_due_jobs(self) -> list[Any]:
        if self.job_worker is None:
            return []
        runs = []
        while True:
            run = self.job_worker.run_once()
            if run is None:
                break
            runs.append(run)
        return runs

    def available_eval_providers(self) -> list[str]:
        """Providers this process can really run an evaluation with.

        ``rulebased`` always works. ``gemini`` needs a configured key. ``ollama``
        only exists on the machine running it, so a serverless deployment can
        never reach it and must not advertise it.
        """
        now = time.monotonic()
        cached = self._eval_providers_cache
        if cached is not None and (now - cached[0]) < 60.0:
            return list(cached[1])
        providers = ["rulebased"]
        if self.settings.gemini_api_key:
            providers.append("gemini")
        if not self.settings.serverless and ollama_available(
            self.settings.ollama_base_url, self.settings.ollama_model
        ):
            providers.append("ollama")
        self._eval_providers_cache = (now, list(providers))
        return providers

    def health(self) -> dict[str, Any]:
        db_ok = True
        try:
            self.db.list_tasks(limit=1)
            counts = self.db.job_counts()
        except Exception:  # noqa: BLE001
            db_ok = False
            counts = {}
        provider_healthy = True
        try:
            now = time.monotonic()
            cached = self._provider_health_cache
            if cached is not None and (now - cached[0]) < 30.0:
                provider_healthy = cached[1]
            else:
                provider_healthy = bool(self.provider.health())
                self._provider_health_cache = (now, provider_healthy)
        except Exception:  # noqa: BLE001
            provider_healthy = False
            self._provider_health_cache = (time.monotonic(), False)
        return {
            "status": "ok" if db_ok and provider_healthy else "degraded",
            "provider": self.provider.name,
            "provider_healthy": provider_healthy,
            "database": db_ok,
            "checkpointer": self.settings.checkpoint_backend,
            "queue_backend": self.settings.queue_backend,
            "queue_pending": counts.get("pending", 0) + counts.get("running", 0),
            "serverless": self.settings.serverless,
            "eval_providers": self.available_eval_providers(),
        }
