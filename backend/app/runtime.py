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
    gemini_available,
    ollama_available,
)
from .queue.handlers import demo_handlers
from .queue.local import LocalJobWorker, SQLiteJobQueue
from .schemas import (
    ApprovalRecord,
    ApprovalStatus,
    JobRecord,
    MemoryFact,
    RefundProposal,
    TaskCreateRequest,
    TaskRecord,
    TaskStatus,
    TaskView,
)
from .tools import ToolError, Toolbox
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
        # Any model-backed provider gets a deterministic safety net at runtime,
        # including an explicitly requested one. ``build_provider`` still fails
        # loudly at startup if an explicit provider is unhealthy, but a later
        # timeout or malformed response degrades to the rule-based router and is
        # recorded as a fallback instead of failing the whole task.
        if selected.name.startswith(("ollama", "gemini")):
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
        # One lock per conversation instead of one process-wide lock. Different
        # customers can invoke the graph concurrently; the same thread cannot
        # race two /continue or approval resumes.
        self._thread_locks: dict[str, threading.RLock] = {}
        self._thread_locks_guard = threading.Lock()
        self._provider_health_cache: tuple[float, bool] | None = None
        self._eval_providers_cache: tuple[float, list[str]] | None = None
        self._metrics: dict[str, int] = {
            "tasks_started": 0,
            "tasks_failed": 0,
            "approvals_decided": 0,
            "reconcile_runs": 0,
        }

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
        if self.settings.reconcile_on_startup:
            try:
                self.reconcile()
            except Exception:  # noqa: BLE001 - startup repair must not block serving
                logger.exception("Startup reconciliation failed")
        if should_start and self.job_worker is not None:
            self._start_worker()

    # --------------------------------------------------------------- lifecycle
    def _lock_for(self, key: str) -> threading.RLock:
        with self._thread_locks_guard:
            lock = self._thread_locks.get(key)
            if lock is None:
                lock = threading.RLock()
                self._thread_locks[key] = lock
            return lock

    def _recursion_limit(self) -> int:
        # LangGraph's recursion limit counts graph steps, not application steps.
        # Leave room for validation, routing, worker, result validation and
        # finalization on every turn while still bounding runaway graphs.
        return max(40, self.settings.max_workflow_steps * 6 + 20)

    def metrics(self) -> dict[str, int]:
        counts = self.db.job_counts()
        return {
            **self._metrics,
            "tasks_total": self.db.count_tasks(),
            "jobs_pending": counts.get("pending", 0),
            "jobs_running": counts.get("running", 0),
            "jobs_dead_letter": counts.get("dead_letter", 0),
            "memory_facts": self.db.memory_count(),
        }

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
            self._worker_thread.join(timeout=self.settings.queue_shutdown_timeout_seconds)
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
        idempotency_key: str | None = None,
    ) -> TaskView:
        request = TaskCreateRequest(
            user_id=user_id,
            message=message,
            case_id=case_id,
            thread_id=thread_id,
            idempotency_key=idempotency_key,
        )
        if request.thread_id:
            return self._continue_task(request)
        return self._new_task(request)

    def _new_task(self, request: TaskCreateRequest) -> TaskView:
        # An unknown customer is not rejected at the API boundary: the workflow
        # must record a safe, auditable failure ("no billing profile") rather
        # than leaking whether an id exists. The tools enforce data access.
        if request.idempotency_key:
            existing = self.db.find_task_by_idempotency(
                request.user_id, request.idempotency_key
            )
            if existing is not None:
                return self.get_task_view(existing.task_id)
        task_id = f"task_{uuid4().hex[:16]}"
        trace_id = f"tr_{uuid4().hex[:16]}"
        thread_id = task_id
        case_id = request.case_id or f"case_{task_id[-10:]}"
        now = utcnow_iso()
        try:
            self.db.upsert_task(
                task_id=task_id,
                thread_id=thread_id,
                trace_id=trace_id,
                user_id=request.user_id,
                case_id=case_id,
                request=request.message,
                request_preview=mask_sensitive(request.message, 200),
                idempotency_key=request.idempotency_key,
                status=TaskStatus.RUNNING.value,
                provider=self.provider.name,
                step_count=0,
                max_steps=self.settings.max_workflow_steps,
                created_at=now,
            )
        except sqlite3.IntegrityError:
            # Two concurrent submissions with the same Idempotency-Key: the
            # unique index picks a winner. Return that task instead of a 500.
            existing = (
                self.db.find_task_by_idempotency(
                    request.user_id, request.idempotency_key or ""
                )
                if request.idempotency_key
                else None
            )
            if existing is not None:
                return self.get_task_view(existing.task_id)
            raise
        self._metrics["tasks_started"] += 1
        self.db.add_event(
            task_id,
            trace_id,
            "task_created",
            {
                "user_id": request.user_id,
                "case_id": case_id,
                "provider": self.provider.name,
                "request_preview": mask_sensitive(request.message, 200),
                "idempotency_key": request.idempotency_key,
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
            max_result_retries=self.settings.max_result_retries,
        )
        with self._lock_for(thread_id):
            try:
                self.graph.invoke(
                    state,
                    {
                        "configurable": {"thread_id": thread_id},
                        "recursion_limit": self._recursion_limit(),
                    },
                )
            except Exception as exc:  # noqa: BLE001
                return self._record_graph_failure(task_id, thread_id, exc)
            return self._persist_from_checkpoint(task_id, thread_id, event="task_finished")

    def _continue_task(self, request: TaskCreateRequest) -> TaskView:
        task = self.db.find_task_by_thread(request.thread_id or "")
        if task is None:
            raise NotFoundError(f"No task found for thread {request.thread_id!r}")
        if request.user_id != task.user_id:
            raise ConflictError("Thread belongs to a different user.")
        config = {
            "configurable": {"thread_id": task.thread_id},
            "recursion_limit": self._recursion_limit(),
        }
        with self._lock_for(task.thread_id):
            # Re-read inside the lock: two concurrent /continue calls must not
            # both pass a stale WAITING_FOR_CLARIFICATION check.
            task = self.db.find_task_by_thread(task.thread_id)
            if task is None:
                raise NotFoundError(f"No task found for thread {request.thread_id!r}")
            if task.status is not TaskStatus.WAITING_FOR_CLARIFICATION:
                raise ConflictError(
                    f"Thread {task.thread_id} is {task.status.value}; only a thread waiting "
                    "for clarification can be continued."
                )
            self.db.add_event(
                task.task_id,
                task.trace_id,
                "task_continued",
                {"request_preview": mask_sensitive(request.message, 200)},
            )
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
        self._metrics["tasks_failed"] += 1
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
            request_preview=mask_sensitive(
                state.get("request", task.request) if state else task.request, 200
            ),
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
            terminal = {
                TaskStatus.COMPLETED.value,
                TaskStatus.REJECTED.value,
                TaskStatus.FAILED.value,
                TaskStatus.OUT_OF_SCOPE.value,
                TaskStatus.MAX_STEPS_EXCEEDED.value,
            }
            db_status = data["status"]
            state_status = state.get("status")
            # A recorded terminal failure must not be walked back to "running"
            # just because an older checkpoint still says the graph was active.
            if not (db_status in terminal and state_status not in terminal):
                data["status"] = state_status or db_status
            data.update(
                {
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

    def list_tasks(
        self,
        limit: int = 50,
        user_id: str | None = None,
        *,
        offset: int = 0,
        status: str | None = None,
    ) -> list[TaskRecord]:
        return self.db.list_tasks(
            limit=limit, user_id=user_id, offset=offset, status=status
        )

    def get_history(self, task_id: str) -> dict[str, Any]:
        task = self.db.get_task(task_id)
        if task is None:
            raise NotFoundError(task_id)
        state = self._state_values(task.thread_id)
        refunds = self.db.list_refunds_for_task(task_id)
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
    def pending_approvals(self, user_id: str | None = None) -> list[ApprovalRecord]:
        return self.db.list_approvals(ApprovalStatus.PENDING, user_id=user_id)

    def list_approvals(
        self,
        status: ApprovalStatus | None = None,
        user_id: str | None = None,
        *,
        limit: int = 100,
        offset: int = 0,
    ) -> list[ApprovalRecord]:
        return self.db.list_approvals(status, limit, user_id=user_id, offset=offset)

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
        task = self.db.get_task(approval.task_id)
        if task is None:
            raise NotFoundError(approval.task_id)
        config = {
            "configurable": {"thread_id": approval.thread_id},
            "recursion_limit": self._recursion_limit(),
        }
        with self._lock_for(approval.thread_id):
            # Re-read inside the lock so two reviewers cannot both submit a
            # decision against the same pending row.
            approval = self.db.get_approval(approval_id)
            if approval is None:
                raise NotFoundError(approval_id)
            if approval.status is not ApprovalStatus.PENDING:
                raise ConflictError(f"Approval is already {approval.status.value}.")
            if approval.expires_at and approval.expires_at <= utcnow_iso():
                self.db.decide_approval(
                    approval_id,
                    ApprovalStatus.REJECTED,
                    "system",
                    "Approval expired before a reviewer decided.",
                )
                raise ConflictError("Approval has expired; nothing was executed.")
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
                # If the graph recorded the decision but died during execution,
                # an approved-but-unexecuted refund is repaired immediately.
                try:
                    self._reconcile_approval(approval_id)
                except Exception:  # noqa: BLE001 - preserve the original error
                    logger.exception("Post-decision reconciliation failed")
                raise RuntimeWorkflowError(message) from exc
            self._metrics["approvals_decided"] += 1
            return self._persist_from_checkpoint(
                task.task_id, task.thread_id, event="approval_resumed"
            )

    # ----------------------------------------------------------- reconciliation
    def _reconcile_approval(self, approval_id: str) -> dict[str, Any]:
        approval = self.db.get_approval(approval_id)
        if approval is None or approval.status is not ApprovalStatus.APPROVED:
            return {"approval_id": approval_id, "repaired": False}
        task = self.db.get_task(approval.task_id)
        if task is None:
            return {"approval_id": approval_id, "repaired": False, "reason": "task missing"}
        existing = self.db.list_refunds_for_task(approval.task_id)
        if existing:
            return {"approval_id": approval_id, "repaired": False, "reason": "already executed"}
        raw_proposal = (approval.context or {}).get("proposal")
        if not raw_proposal:
            return {"approval_id": approval_id, "repaired": False, "reason": "no proposal"}
        proposal = RefundProposal.model_validate(raw_proposal)
        proposal.approval_id = approval.approval_id
        try:
            execution = self.toolbox.execute_refund(
                proposal,
                task_id=approval.task_id,
                approval_id=approval.approval_id,
                policy_auto=False,
            )
        except ToolError as exc:
            return {
                "approval_id": approval_id,
                "repaired": False,
                "reason": exc.code,
                "detail": exc.message,
            }
        self.db.add_event(
            approval.task_id,
            task.trace_id,
            "approval_reconciled",
            {
                "approval_id": approval_id,
                "refund_id": execution.get("confirmation_id"),
                "duplicate": execution.get("duplicate", False),
            },
        )
        # The business record now matches the human decision. The checkpoint may
        # still be paused; mark the task completed so the API does not show it
        # as waiting forever.
        self.db.upsert_task(
            task_id=task.task_id,
            status=TaskStatus.COMPLETED.value,
            final_response=(
                f"Human-approved refund of ₹{proposal.amount_inr:.2f} for invoice "
                f"{proposal.invoice_id} was executed during reconciliation."
            ),
            pending_approval_id=None,
            worker="billing",
        )
        return {
            "approval_id": approval_id,
            "repaired": True,
            "refund_id": execution.get("confirmation_id"),
        }

    def reconcile(self) -> dict[str, Any]:
        """Repair cross-store drift and expired work. Safe to call repeatedly."""
        self._metrics["reconcile_runs"] += 1
        expired = self.db.expire_stale_approvals()
        recovered_jobs = self.db.recover_stale_jobs()
        repaired: list[dict[str, Any]] = []
        errors: list[dict[str, Any]] = []
        for approval in self.db.list_approvals(ApprovalStatus.APPROVED, limit=500):
            try:
                result = self._reconcile_approval(approval.approval_id)
            except Exception as exc:  # noqa: BLE001
                errors.append(
                    {
                        "approval_id": approval.approval_id,
                        "error": mask_sensitive(f"{type(exc).__name__}: {exc}", 300),
                    }
                )
                continue
            if result.get("repaired"):
                repaired.append(result)
        return {
            "expired_approvals": expired,
            "recovered_jobs": recovered_jobs,
            "repaired_approvals": repaired,
            "errors": errors,
        }

    # ----------------------------------------------------------------- memory
    def get_memory(
        self, user_id: str, *, query: str | None = None, limit: int = 200
    ) -> list[MemoryFact]:
        return self.memory.recall(
            user_id, query=query, all_scopes=True, limit=limit
        )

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

    def memory_history(self, user_id: str, key: str | None = None) -> list[dict[str, Any]]:
        return self.memory.history(user_id, key=key)

    def memory_stats(self, user_id: str) -> dict[str, Any]:
        return self.memory.stats(user_id)

    def purge_user_data(self, user_id: str) -> dict[str, int]:
        return self.db.purge_user_data(user_id)

    def delete_task(self, task_id: str) -> int:
        return self.db.delete_task_data(task_id)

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
        self,
        status: str | None = None,
        limit: int = 100,
        include_history: bool = False,
        *,
        offset: int = 0,
    ) -> list[JobRecord]:
        # The queue interface predates pagination; slice after a bounded fetch
        # so the API can paginate without a second method on every adapter.
        offset = max(0, offset)
        return self.queue.list_jobs(status, limit + offset, include_history)[offset:]

    def run_due_jobs(self, limit: int = 100) -> list[Any]:
        if self.job_worker is None:
            return []
        runs = []
        for _ in range(max(1, limit)):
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
        if gemini_available(self.settings):
            providers.append("gemini")
        if not self.settings.serverless and ollama_available(
            self.settings.ollama_base_url, self.settings.ollama_model
        ):
            providers.append("ollama")
        self._eval_providers_cache = (now, list(providers))
        return providers

    def auth_mode(self) -> str:
        return "api_key" if (self.settings.api_key or self.settings.api_keys) else "demo"

    def provider_usage(self) -> dict[str, int]:
        getter = getattr(self.provider, "usage", None)
        return getter() if callable(getter) else {}

    def health(self) -> dict[str, Any]:
        db_ok = True
        try:
            self.db.list_tasks(limit=1)
            counts = self.db.job_counts()
            memory_facts = self.db.memory_count()
        except Exception:  # noqa: BLE001
            db_ok = False
            counts = {}
            memory_facts = 0
        checkpointer_ok = True
        try:
            # A throwaway thread id is enough to prove the saver can read/write
            # its schema; an empty result is expected.
            self.graph.get_state({"configurable": {"thread_id": "__healthcheck__"}})
        except Exception:  # noqa: BLE001
            checkpointer_ok = False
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
        stale = self.db.stale_job_count() if db_ok else 0
        return {
            "status": (
                "ok"
                if db_ok and checkpointer_ok and provider_healthy and stale == 0
                else "degraded"
            ),
            "provider": self.provider.name,
            "provider_healthy": provider_healthy,
            "database": db_ok,
            "checkpointer": self.settings.checkpoint_backend,
            "checkpointer_healthy": checkpointer_ok,
            "queue_backend": self.settings.queue_backend,
            "queue_pending": counts.get("pending", 0),
            "queue_running": counts.get("running", 0),
            "queue_stale": stale,
            "memory_facts": memory_facts,
            "serverless": self.settings.serverless,
            "eval_providers": self.available_eval_providers(),
            "auth_mode": self.auth_mode(),
        }
