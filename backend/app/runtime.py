"""Application runtime: dependencies, persistence, graph invocation and API helpers."""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import sqlite3
import threading
import time
import traceback
from typing import Any
from uuid import uuid4

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.types import Command

from .accounts import SessionSigner, hash_password, normalize_email, verify_password
from .config import Settings, get_settings
from .db import AccountExistsError, Database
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
from .shared import build_shared_store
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
from .utils import (
    identity_token,
    is_past,
    iso_after,
    mask_sensitive,
    sign_payload,
    stable_id,
    utcnow_iso,
    verify_payload,
)

logger = get_logger(__name__)


class NotFoundError(Exception):
    pass


class ConflictError(Exception):
    pass


class RuntimeWorkflowError(Exception):
    pass


class InvalidCredentials(Exception):
    """Wrong email/password; the API answers 401 without saying which."""
    pass


# Used only when the operator has not configured a shared secret. A random
# per-process value means tokens still work for this instance (the common
# cold-start retry) but cannot be forged from the public source. A deployment
# with more than one long-lived process should set APPROVAL_TOKEN_SECRET so
# tokens survive a restart and verify across workers.
_PROCESS_APPROVAL_SECRET = secrets.token_urlsafe(48)
# Same fallback idea for account sessions: per-process signing keeps a warm
# instance usable without shipping a secret in source, but a restart signs
# everyone out. Set ACCOUNT_SECRET in a real deployment.
_PROCESS_ACCOUNT_SECRET = secrets.token_urlsafe(48)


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
        self.shared = build_shared_store(
            self.settings.shared_database_url,
            timeout=self.settings.shared_connect_timeout_seconds,
        )
        if self.shared is not None:
            self.db.on_approval_created = self._mirror_shared_approval
            self.db.on_approval_decided = self.shared.mark_decided
        self.memory = MemoryService(self.db, self.settings)
        # Sessions are stateless: the token carries the account id and the API
        # re-reads the row, so a role change or deletion applies immediately.
        self.sessions = SessionSigner(
            (self.settings.account_secret or self.settings.approval_token_secret or "").strip()
            or _PROCESS_ACCOUNT_SECRET,
            ttl_seconds=max(1, self.settings.account_session_hours) * 3600,
        )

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
        self.checkpointer_backend = getattr(self, "checkpointer_backend", "sqlite")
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
        # When a shared ledger is configured, store LangGraph checkpoints in the
        # same Postgres so paused workflows resume on any instance that can reach
        # the ledger. Fall back to the local SQLite file otherwise (or if the
        # Postgres saver cannot be initialised).
        if self.shared is not None and (self.settings.shared_database_url or "").strip():
            try:
                import psycopg
                from langgraph.checkpoint.postgres import PostgresSaver

                conn = psycopg.connect(
                    self.settings.shared_database_url,
                    autocommit=True,
                    prepare_threshold=0,
                )
                saver = PostgresSaver(conn)
                saver.setup()
                self.checkpointer_backend = "postgres"
                return saver, conn.close
            except Exception:  # noqa: BLE001
                # Keep the demo running on the local store if Postgres is unhappy.
                pass
        conn = self._open_checkpoint_sqlite()
        saver = SqliteSaver(conn)
        saver.setup()
        self.checkpointer_backend = "sqlite"
        return saver, conn.close

    def _open_checkpoint_sqlite(self) -> sqlite3.Connection:
        """Open the checkpoint store with the same care as the business DB.

        A conversation that paused for approval lives nowhere else, so take a
        one-generation online backup before opening it and fail loudly if the
        file is corrupt instead of silently resuming from a partial state.
        """
        path = self.settings.checkpoint_file
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            if path.exists() and path.stat().st_size > 0:
                backup = path.with_suffix(path.suffix + ".bak")
                source = sqlite3.connect(path)
                target = sqlite3.connect(backup)
                try:
                    source.backup(target)
                finally:
                    target.close()
                    source.close()
        except (OSError, sqlite3.Error):
            pass
        conn = sqlite3.connect(str(path), check_same_thread=False)
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("PRAGMA journal_mode=WAL")
        integrity = conn.execute("PRAGMA integrity_check").fetchone()
        if integrity is None or str(integrity[0]).lower() != "ok":
            conn.close()
            raise RuntimeError(
                f"Checkpoint database integrity check failed: {integrity}"
            )
        return conn

    def _delete_checkpoint_thread(self, thread_id: str) -> None:
        """Remove a conversation from the checkpoint store when its data is erased."""
        delete = getattr(self.checkpointer, "delete_thread", None)
        if not callable(delete):
            return
        try:
            delete(thread_id)
        except Exception as exc:  # noqa: BLE001 - best effort during erasure
            logger.warning("Could not delete checkpoint thread %s: %s", thread_id, exc)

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

    def _mirror_shared_approval(self, approval: ApprovalRecord) -> None:
        if self.shared is None:
            return
        try:
            self.shared.mirror_approval(self._with_resume_token(approval))
        except Exception as exc:  # noqa: BLE001 - the local record is authoritative
            logger.warning("Could not mirror approval to the shared store: %s", exc)

    def _mirror_shared_task(self, view: TaskView) -> None:
        if self.shared is None:
            return
        try:
            events = self.db.list_events(view.task_id)
        except Exception:  # noqa: BLE001 - events are best-effort
            events = []
        try:
            self.shared.mirror_task(view, events)
        except Exception as exc:  # noqa: BLE001 - the local record is authoritative
            logger.warning("Could not mirror task to the shared store: %s", exc)

    def _shared_snapshot(self, task_id: str) -> dict[str, Any] | None:
        if self.shared is None:
            return None
        try:
            return self.shared.get_task(task_id)
        except Exception as exc:  # noqa: BLE001 - optional infrastructure
            logger.warning("Could not read task from the shared store: %s", exc)
            return None

    def _new_task(
        self, request: TaskCreateRequest, *, forced_task_id: str | None = None
    ) -> TaskView:
        # An unknown customer is not rejected at the API boundary: the workflow
        # must record a safe, auditable failure ("no billing profile") rather
        # than leaking whether an id exists. The tools enforce data access.
        if request.idempotency_key:
            existing = self.db.find_task_by_idempotency(
                request.user_id, request.idempotency_key
            )
            if existing is not None:
                return self.get_task_view(existing.task_id)
        task_id = forced_task_id or f"task_{uuid4().hex[:16]}"
        claim: dict[str, Any] | None = None
        if request.idempotency_key and self.shared is not None:
            claim = self.shared.claim_idempotency(
                user_id=request.user_id,
                key=request.idempotency_key,
                task_id=task_id,
                stale_seconds=self.settings.shared_claim_stale_seconds,
            )
            if claim is not None and claim["state"] == "complete":
                try:
                    return TaskView.model_validate(claim["payload"])
                except Exception:  # noqa: BLE001 - fall back to a fresh task
                    logger.warning("Ignoring a malformed shared idempotency result")
            if claim is not None and claim["state"] == "busy":
                raise ConflictError(
                    "This request is still being processed. Please wait a moment."
                )

        def finish(view: TaskView) -> TaskView:
            if claim is not None and request.idempotency_key and self.shared is not None:
                self.shared.complete_idempotency(
                    user_id=request.user_id,
                    key=request.idempotency_key,
                    task_id=task_id,
                    payload=view.model_dump(mode="json"),
                )
            return view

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
                return finish(self.get_task_view(existing.task_id))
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
                return finish(self._record_graph_failure(task_id, thread_id, exc))
            return finish(
                self._persist_from_checkpoint(task_id, thread_id, event="task_finished")
            )

    def _continue_task(self, request: TaskCreateRequest) -> TaskView:
        if request.idempotency_key:
            prior = self.db.find_idempotency_task(
                request.user_id, request.idempotency_key
            )
            if prior is not None:
                return self.get_task_view(prior)
        task = self.db.find_task_by_thread(request.thread_id or "")
        if task is None:
            raise NotFoundError("No request was found for that conversation.")
        if request.user_id != task.user_id:
            raise ConflictError("Those messages belong to a different customer.")
        config = {
            "configurable": {"thread_id": task.thread_id},
            "recursion_limit": self._recursion_limit(),
        }
        with self._lock_for(task.thread_id):
            # Re-read inside the lock: two concurrent /continue calls must not
            # both pass a stale WAITING_FOR_CLARIFICATION check.
            task = self.db.find_task_by_thread(task.thread_id)
            if task is None:
                raise NotFoundError("No request was found for that conversation.")
            if task.status is not TaskStatus.WAITING_FOR_CLARIFICATION:
                # A concurrent retry may have completed while this call waited
                # for the lock. Return its result instead of a spurious 409.
                if request.idempotency_key:
                    prior = self.db.find_idempotency_task(
                        request.user_id, request.idempotency_key
                    )
                    if prior is not None:
                        return self.get_task_view(prior)
                raise ConflictError(
                    "Only a conversation that is waiting for more detail can be continued."
                )
            claim: dict[str, Any] | None = None
            if request.idempotency_key and self.shared is not None:
                # Cross-instance claim: a retry that lands on another serverless
                # instance must not run the same continuation twice.
                claim = self.shared.claim_idempotency(
                    user_id=request.user_id,
                    key=request.idempotency_key,
                    task_id=task.task_id,
                    stale_seconds=self.settings.shared_claim_stale_seconds,
                )
                if claim is not None and claim["state"] == "complete":
                    try:
                        view = TaskView.model_validate(claim["payload"])
                    except Exception:  # noqa: BLE001 - fall back to a fresh turn
                        logger.warning("Ignoring a malformed shared continuation result")
                    else:
                        self.db.record_idempotency(
                            request.user_id, request.idempotency_key, task.task_id
                        )
                        return view
                if claim is not None and claim["state"] == "busy":
                    raise ConflictError(
                        "This reply is still being processed. Please wait a moment."
                    )
            self.db.add_event(
                task.task_id,
                task.trace_id,
                "task_continued",
                {"request_preview": mask_sensitive(request.message, 200)},
            )
            # A clarification answer is usually just the missing detail ("₹500
            # for INV-1001") and has no intent words of its own. Keep the
            # original request in front of it so routing and refund parsing see
            # the whole ask, and so the saved request is not overwritten by the
            # answer. The fallback matches the serverless rebuild path.
            answer = request.message.strip()
            combined = f"{task.request.strip()}\n\nMore detail: {answer}"
            if len(combined) > self.settings.max_request_chars:
                combined = answer
            try:
                self.graph.invoke(
                    {"request": combined, "display_request": answer}, config
                )
            except Exception as exc:  # noqa: BLE001
                view = self._record_graph_failure(task.task_id, task.thread_id, exc)
                self._remember_continuation(request, view)
                return view
            view = self._persist_from_checkpoint(
                task.task_id, task.thread_id, event="task_continued_finished"
            )
            self._remember_continuation(request, view)
            return view

    def _remember_continuation(
        self, request: TaskCreateRequest, view: TaskView
    ) -> None:
        """Persist the continuation key locally and in the shared ledger."""
        if not request.idempotency_key:
            return
        self.db.record_idempotency(
            request.user_id, request.idempotency_key, view.task_id
        )
        if self.shared is not None:
            self.shared.complete_idempotency(
                user_id=request.user_id,
                key=request.idempotency_key,
                task_id=view.task_id,
                payload=view.model_dump(mode="json"),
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
                "The request could not be completed safely. No unconfirmed action was "
                "reported as complete."
            ),
            step_count=(task.step_count if task else 0),
        )
        self._mirror_shared_task(self.get_task_view(task_id))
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
        view = self.get_task_view(task_id, state=state)
        self._mirror_shared_task(view)
        return view

    def _state_values(self, thread_id: str) -> dict[str, Any]:
        try:
            snapshot = self.graph.get_state({"configurable": {"thread_id": thread_id}})
            return dict(snapshot.values or {})
        except Exception:  # noqa: BLE001 - no checkpoint yet
            return {}

    def get_task_view(self, task_id: str, state: dict[str, Any] | None = None) -> TaskView:
        task = self.db.get_task(task_id)
        if task is None:
            # This instance never saw the task (serverless cold start or a
            # sibling replica). The shared ledger's display copy still lets the
            # console list and open it instead of showing a 404.
            snapshot = self._shared_snapshot(task_id)
            if snapshot is not None:
                return snapshot["task"]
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
                    "clarification_question": state.get(
                        "clarification_question", data["clarification_question"]
                    ),
                    "step_count": state.get("step_count", data["step_count"]),
                    "provider": state.get("provider", data["provider"]),
                }
            )
            # An approval replayed on a fresh instance writes the answer to the
            # task row but can leave the old paused checkpoint behind. Only a
            # non-empty state reply may replace the recorded one, otherwise a
            # recovered request would render as completed with a blank answer.
            state_response = state.get("final_response")
            if isinstance(state_response, str) and state_response.strip():
                data["final_response"] = state_response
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
            approval=self._with_resume_token(approval) if approval else None,
            memory_used=list((state or {}).get("memory_used", [])),
            conversation=list((state or {}).get("conversation", [])),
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
        local = self.db.list_tasks(
            limit=limit + offset, user_id=user_id, offset=0, status=status
        )
        if self.shared is None:
            return local[offset:]
        # Merge the shared display copies so Activity still shows work created on
        # an instance this one has not seen. The local row wins on a tie because
        # it is authoritative for that instance.
        shared = self.shared.list_tasks(
            limit=limit + offset,
            offset=0,
            user_id=user_id,
            status=status,
        )
        seen = {item.task_id for item in local}
        merged = [*local, *(item for item in shared if item.task_id not in seen)]
        merged.sort(key=lambda item: item.updated_at, reverse=True)
        return merged[offset : offset + limit]

    def get_history(self, task_id: str) -> dict[str, Any]:
        task = self.db.get_task(task_id)
        if task is None:
            # The shared snapshot carries the task, its approval and the
            # execution events. Case notes and refund rows are not part of it,
            # so those are returned empty rather than invented.
            snapshot = self._shared_snapshot(task_id)
            if snapshot is None:
                raise NotFoundError(task_id)
            view = snapshot["task"]
            approval = view.approval
            return {
                "task": view.model_dump(mode="json"),
                "events": snapshot["events"],
                "execution_log": view.execution_log,
                "route_history": [],
                "worker_results": view.worker_results,
                "conversation": [],
                "approval": approval.model_dump(mode="json") if approval else None,
                "case_notes": [],
                "refunds": [],
                "source": "shared_snapshot",
            }
        state = self._state_values(task.thread_id)
        refunds = self.db.list_refunds_for_task(task_id)
        approval = self.db.get_approval_for_task(task_id)
        if approval is not None:
            approval = self._with_resume_token(approval)
        return {
            "task": self.get_task_view(task_id, state=state).model_dump(mode="json"),
            "events": self.db.list_events(task_id, limit=self.settings.max_audit_items),
            "execution_log": state.get("execution_log", []),
            "route_history": state.get("route_history", []),
            "worker_results": state.get("worker_results", []),
            "conversation": state.get("conversation", []),
            "approval": approval.model_dump(mode="json") if approval else None,
            "case_notes": self.db.list_case_notes(task.case_id),
            "refunds": refunds,
        }

    # -------------------------------------------------------------- approvals
    def _approval_secret(self) -> str:
        """The shared key that makes a recovery token portable and unforgeable.

        ``APPROVAL_TOKEN_SECRET`` is the intended setting for a real
        deployment: it survives restarts and works across replicas. A configured
        API key is a reasonable fallback.

        A serverless deployment usually has neither. Each function instance has
        its own ``/tmp`` database, so a random value persisted there is *not*
        shared and a token signed by one instance is rejected by the next. When
        a Gemini key is configured (already required for the hosted demo), a
        domain-separated HMAC of that key is used instead: stable across every
        instance without introducing another required secret. Only a local,
        single-process deployment with no shared key at all falls back to the
        per-process value.
        """
        if self.settings.approval_token_secret.strip():
            return self.settings.approval_token_secret.strip()
        if self.settings.api_key.strip():
            return self.settings.api_key.strip()
        first = (self.settings.api_keys or "").split(",")[0].split(":")[0].strip()
        if first:
            return first
        gemini_key = self.settings.gemini_api_key.strip()
        if gemini_key:
            return hmac.new(
                gemini_key.encode("utf-8"),
                b"support-ops.approval-token.v1",
                hashlib.sha256,
            ).hexdigest()
        # No configured shared secret: a value persisted in this DB lets tokens
        # survive a process restart against the same database; otherwise use the
        # process-global value (shared by tests in one process) and persist it.
        stored = self.db.get_meta("approval_secret")
        if stored:
            return stored
        self.db.set_meta("approval_secret", _PROCESS_APPROVAL_SECRET)
        return _PROCESS_APPROVAL_SECRET

    def _with_resume_token(self, approval: ApprovalRecord) -> ApprovalRecord:
        if approval.status is not ApprovalStatus.PENDING:
            return approval
        task = self.db.get_task(approval.task_id)
        if task is None:
            return approval
        # Carry a compact snapshot of case memory so a fresh instance can
        # restore it instead of losing the conversation context.
        memory_snapshot = []
        try:
            facts = self.db.recall(
                approval.user_id,
                case_id=approval.case_id,
                include_global=False,
                all_scopes=False,
                limit=20,
            )
            memory_snapshot = [
                {
                    "key": f.key,
                    "value": f.value,
                    "category": f.category,
                    "confidence": f.confidence,
                }
                for f in facts
            ]
        except Exception:  # noqa: BLE001 - memory is best-effort
            memory_snapshot = []
        payload = {
            "v": 1,
            "approval_id": approval.approval_id,
            "task_id": approval.task_id,
            "thread_id": approval.thread_id,
            "user_id": approval.user_id,
            "case_id": approval.case_id,
            "action_type": approval.action_type,
            "amount_inr": approval.amount_inr,
            "expires_at": approval.expires_at,
            "request": task.request,
            # Carrying the prepared proposal and provider lets a fresh instance
            # apply the decision without re-running (and re-asking) the model.
            "proposal": (approval.context or {}).get("proposal"),
            "provider": task.provider,
            "memory": memory_snapshot,
        }
        return approval.model_copy(
            update={"resume_token": sign_payload(payload, self._approval_secret())}
        )

    def pending_approvals(self, user_id: str | None = None) -> list[ApprovalRecord]:
        local = self.db.list_approvals(ApprovalStatus.PENDING, user_id=user_id)
        # Serverless hosts never run the admin reconcile loop, so close overdue
        # approvals on read. This also marks the shared row through the normal
        # decision hook; the API then never offers an action that would 409.
        if any(is_past(item.expires_at) for item in local):
            self.db.expire_stale_approvals()
        local = [
            self._with_resume_token(item)
            for item in local
            if not is_past(item.expires_at)
        ]
        if self.shared is None:
            return local
        # A decision taken on another instance may have left this instance's
        # local copy stale. Trust the shared verdict and hide those rows.
        decided = self.shared.decided_ids([item.approval_id for item in local])
        local = [item for item in local if item.approval_id not in decided]
        known = {item.approval_id for item in local}
        # A fresh instance may have no local row at all. The signed token in the
        # shared record still lets the console display and replay the decision.
        for item in self.shared.pending_approvals(user_id):
            if item.approval_id not in known:
                local.append(item)
                known.add(item.approval_id)
        return local

    def list_approvals(
        self,
        status: ApprovalStatus | None = None,
        user_id: str | None = None,
        *,
        limit: int = 100,
        offset: int = 0,
    ) -> list[ApprovalRecord]:
        # The API's pending list must include the shared ledger, not only this
        # instance's SQLite file.
        if status is ApprovalStatus.PENDING:
            return self.pending_approvals(user_id)[offset : offset + limit]
        return [
            self._with_resume_token(item)
            for item in self.db.list_approvals(status, limit, user_id=user_id, offset=offset)
        ]

    def decide_approval(
        self,
        approval_id: str,
        *,
        approve: bool,
        decided_by: str = "reviewer",
        note: str = "",
        scoped_user_id: str | None = None,
    ) -> TaskView:
        approval = self.db.get_approval(approval_id)
        if approval is None:
            raise NotFoundError(approval_id)
        if scoped_user_id is not None and approval.user_id != scoped_user_id:
            # Hide another customer's approval rather than confirming it exists.
            raise NotFoundError("Approval not found")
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
            if scoped_user_id is not None and approval.user_id != scoped_user_id:
                raise NotFoundError("Approval not found")
            if approval.status is not ApprovalStatus.PENDING:
                raise ConflictError("This approval has already been decided.")
            if approval.expires_at and approval.expires_at <= utcnow_iso():
                self.db.decide_approval(
                    approval_id,
                    ApprovalStatus.REJECTED,
                    "system",
                    "Approval expired before a reviewer decided.",
                )
                raise ConflictError("Approval expired; nothing was sent.")
            # Segregation of duties: a requester may not approve their own
            # refund, even when a single shared reviewer key is in use. This
            # closes the most common single-reviewer abuse path without a full
            # identity system.
            if identity_token(decided_by) == identity_token(approval.user_id):
                raise ConflictError(
                    "A requester cannot approve or reject their own approval."
                )
            snapshot = self.graph.get_state(config)
            if "approval_gate" not in (snapshot.next or ()):
                raise ConflictError("This request is no longer waiting for a decision.")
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
            try:
                self.db.add_audit(
                    decided_by,
                    "approval_decision",
                    approval_id,
                    {"approved": approve, "task_id": task.task_id},
                )
            except Exception:  # noqa: BLE001
                pass
            return self._persist_from_checkpoint(
                task.task_id, task.thread_id, event="approval_resumed"
            )

    def replay_approval(
        self,
        token: str,
        *,
        approve: bool,
        decided_by: str = "reviewer",
        note: str = "",
        scoped_user_id: str | None = None,
    ) -> TaskView:
        """Apply a pending decision even if this instance lost the SQLite file.

        Serverless hosts give each instance its own ``/tmp``, so a decision can
        land on an instance that never saw the task. The signed token carries
        the original request and approval metadata; this method rebuilds the
        workflow with the same task id, then applies the decision through the
        normal review gate. Idempotent on one instance, and never executes a
        refund without an approval row.
        """
        payload = verify_payload(token, self._approval_secret())
        if payload is None or payload.get("v") != 1:
            raise ConflictError("This approval link is not valid. Please open the request again.")
        expires_at = str(payload.get("expires_at") or "")
        if expires_at and is_past(expires_at):
            raise ConflictError("Approval expired; nothing was sent.")
        task_id = str(payload.get("task_id") or "")
        user_id = str(payload.get("user_id") or "")
        case_id = str(payload.get("case_id") or "")
        request_text = str(payload.get("request") or "")
        if scoped_user_id is not None and user_id != scoped_user_id:
            # The token is unguessable, but an opted-in caller must still not
            # replay a decision for a different customer.
            raise NotFoundError("Approval not found")
        if not re.fullmatch(r"task_[a-f0-9]{16}", task_id) or not user_id or not request_text:
            raise ConflictError("This approval link is incomplete. Please open the request again.")

        terminal = {
            TaskStatus.COMPLETED,
            TaskStatus.REJECTED,
            TaskStatus.FAILED,
            TaskStatus.OUT_OF_SCOPE,
            TaskStatus.MAX_STEPS_EXCEEDED,
        }
        with self._lock_for(task_id):
            task = self.db.get_task(task_id)
            if task is not None:
                if task.user_id != user_id or task.request != request_text:
                    raise ConflictError("This request no longer matches the original approval.")
                approval = self.db.get_approval_for_task(task_id)
                if approval is not None and approval.status is ApprovalStatus.PENDING:
                    try:
                        return self.decide_approval(
                            approval.approval_id,
                            approve=approve,
                            decided_by=decided_by,
                            note=note,
                        )
                    except ConflictError as exc:
                        # The business row survived but the checkpoint did not
                        # (e.g. a serverless instance that lost its SQLite
                        # file). Fall back to rebuilding the refund from the
                        # signed proposal instead of failing the decision.
                        if "not paused" not in str(exc).lower() and "not at the approval" not in str(exc).lower():
                            raise
                        proposal_data = (approval.context or {}).get("proposal")
                        if isinstance(proposal_data, dict) and proposal_data:
                            return self._apply_replayed_decision(
                                task_id=task_id,
                                user_id=task.user_id,
                                case_id=task.case_id,
                                request_text=task.request,
                                proposal_data=proposal_data,
                                provider=task.provider,
                                approval_amount=approval.amount_inr,
                                expires_at=approval.expires_at,
                                memory_snapshot=None,
                                approve=approve,
                                decided_by=decided_by,
                                note=note,
                            )
                        raise
                if task.status in terminal:
                    return self.get_task_view(task_id)
                raise ConflictError("This request is no longer waiting for approval.")

            proposal_data = payload.get("proposal")
            # Prefer the signed proposal: it lets us apply the decision
            # deterministically on a fresh instance without re-running the
            # (possibly LLM-backed) workflow, which might not pause again.
            if isinstance(proposal_data, dict) and proposal_data:
                return self._apply_replayed_decision(
                    task_id=task_id,
                    user_id=user_id,
                    case_id=case_id,
                    request_text=request_text,
                    proposal_data=proposal_data,
                    provider=str(payload.get("provider") or "rulebased"),
                    approval_amount=payload.get("amount_inr"),
                    expires_at=expires_at,
                    memory_snapshot=payload.get("memory") or [],
                    approve=approve,
                    decided_by=decided_by,
                    note=note,
                )
            # Legacy tokens without a proposal fall back to rebuilding.
            rebuilt = self._new_task(
                TaskCreateRequest(
                    user_id=user_id,
                    message=request_text,
                    case_id=case_id or None,
                ),
                forced_task_id=task_id,
            )
            approval = rebuilt.approval
            if approval is not None and approval.status is ApprovalStatus.PENDING:
                self._metrics["approval_replays"] = self._metrics.get("approval_replays", 0) + 1
                return self.decide_approval(
                    approval.approval_id,
                    approve=approve,
                    decided_by=decided_by,
                    note=note,
                )
            if rebuilt.status in terminal:
                return rebuilt
            raise ConflictError("This request is no longer waiting for approval.")

    def _apply_replayed_decision(
        self,
        *,
        task_id: str,
        user_id: str,
        case_id: str | None,
        request_text: str,
        proposal_data: dict[str, Any],
        provider: str,
        approval_amount: Any,
        expires_at: str | None,
        memory_snapshot: list[dict[str, Any]] | None = None,
        approve: bool,
        decided_by: str,
        note: str,
    ) -> TaskView:
        """Apply a decision on a fresh instance using the signed proposal.

        This avoids re-running the workflow (and the model) and never
        executes a refund without first recording an approval row.
        """
        from .schemas import RefundProposal, TaskStatus
        from .tools import ToolError

        now = utcnow_iso()
        resolved_case_id = case_id or f"case_{task_id[-10:]}"
        trace_id = f"tr_{uuid4().hex[:16]}"
        # Idempotent: if a row already exists (e.g. a concurrent replay), reuse it.
        task = self.db.get_task(task_id)
        if task is None:
            self.db.upsert_task(
                task_id=task_id,
                thread_id=task_id,
                trace_id=trace_id,
                user_id=user_id,
                case_id=resolved_case_id,
                request=request_text,
                request_preview=mask_sensitive(request_text, 200),
                status=TaskStatus.RUNNING.value,
                provider=provider or "rulebased",
                max_steps=self.settings.max_workflow_steps,
            )
        else:
            if task.user_id != user_id or task.request != request_text:
                raise ConflictError("This request no longer matches the original approval.")

        # Restore carried case memory on this fresh instance (best-effort).
        for fact in memory_snapshot or []:
            if not isinstance(fact, dict):
                continue
            key = str(fact.get("key") or "").strip()
            value = str(fact.get("value") or "").strip()
            if not key or not value:
                continue
            try:
                self.db.remember(
                    user_id,
                    key,
                    value,
                    case_id=resolved_case_id,
                    category=str(fact.get("category") or "general"),
                    confidence=float(fact.get("confidence") or 1.0),
                    source_task_id=task_id,
                )
            except Exception:  # noqa: BLE001
                pass

        proposal = RefundProposal.model_validate(proposal_data)
        if approval_amount is not None and abs(float(approval_amount) - proposal.amount_inr) > 0.01:
            raise ConflictError("The approval amount no longer matches the refund.")

        approval_id = stable_id("apr", task_id, proposal.proposal_id)
        approval = self.db.get_approval(approval_id)
        if approval is None:
            approval = self.db.create_approval(
                ApprovalRecord(
                    approval_id=approval_id,
                    task_id=task_id,
                    thread_id=task_id,
                    user_id=user_id,
                    case_id=resolved_case_id,
                    action_type="refund",
                    amount_inr=proposal.amount_inr,
                    currency="INR",
                    reason=proposal.reason,
                    context={
                        "proposal": proposal.model_dump(mode="json"),
                        "request": mask_sensitive(request_text, 500),
                    },
                    status=ApprovalStatus.PENDING,
                    requested_at=now,
                    expires_at=expires_at or iso_after(now, self.settings.approval_ttl_hours * 3600),
                )
            )

        if approval.status is ApprovalStatus.PENDING:
            target = ApprovalStatus.APPROVED if approve else ApprovalStatus.REJECTED
            if not self.db.decide_approval(approval_id, target, decided_by, note):
                # Already decided concurrently; re-read.
                approval = self.db.get_approval(approval_id)
                if approval is None or approval.status is ApprovalStatus.PENDING:
                    raise ConflictError("Approval is no longer pending.")

        approval = self.db.get_approval(approval_id)
        assert approval is not None

        # Terminal idempotency: if a refund row already exists for this task,
        # do not execute again.
        existing_refunds = self.db.list_refunds_for_task(task_id)

        if approve:
            if not existing_refunds:
                proposal.approval_id = approval_id
                try:
                    execution = self.toolbox.execute_refund(
                        proposal,
                        task_id=task_id,
                        approval_id=approval_id,
                        policy_auto=False,
                    )
                except ToolError as exc:
                    self.db.add_event(task_id, trace_id, "approval_resume_failed", {"approval_id": approval_id, "error": exc.code})
                    self.db.upsert_task(task_id=task_id, status=TaskStatus.FAILED.value, final_response=f"Refund could not be sent: {exc.message}")
                    raise RuntimeWorkflowError(exc.message) from exc
                self.db.add_case_note(
                    resolved_case_id,
                    user_id,
                    task_id,
                    f"Approved refund ₹{proposal.amount_inr:.2f} on {proposal.invoice_id} sent.",
                )
                proposal.status = "executed"
                proposal.refund_id = execution["confirmation_id"]
                final_response = (
                    f"The approved refund of ₹{proposal.amount_inr:.2f} for invoice "
                    f"{proposal.invoice_id} was sent."
                )
            else:
                final_response = "This refund was already sent for this request."
            self.db.upsert_task(
                task_id=task_id,
                status=TaskStatus.COMPLETED.value,
                final_response=final_response,
                pending_approval_id=None,
                clarification_question=None,
            )
        else:
            final_response = f"The refund of ₹{proposal.amount_inr:.2f} for invoice {proposal.invoice_id} was declined by a reviewer. No refund was sent."
            self.db.upsert_task(
                task_id=task_id,
                status=TaskStatus.REJECTED.value,
                final_response=final_response,
                pending_approval_id=None,
                clarification_question=None,
            )

        self.db.add_event(task_id, trace_id, "approval_resumed", {"approval_id": approval_id, "approved": approve, "replayed": True})
        self._metrics["approval_replays"] = self._metrics.get("approval_replays", 0) + 1
        view = self.get_task_view(task_id)
        self._mirror_shared_task(view)
        return view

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
                f"The approved refund of ₹{proposal.amount_inr:.2f} for invoice "
                f"{proposal.invoice_id} was sent while restoring this request."
            ),
            pending_approval_id=None,
            worker="billing",
        )
        self._mirror_shared_task(self.get_task_view(task.task_id))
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
        result = {
            "expired_approvals": expired,
            "recovered_jobs": recovered_jobs,
            "repaired_approvals": repaired,
            "errors": errors,
        }
        try:
            self.db.add_audit("system", "reconcile", None, result)
        except Exception:  # noqa: BLE001
            pass
        return result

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
        # Collect thread ids first: once the task rows are gone there is no way
        # to find the checkpoint threads that still hold the full conversation.
        thread_ids = self.db.thread_ids_for_user(user_id)
        result = self.db.purge_user_data(user_id)
        for thread_id in thread_ids:
            self._delete_checkpoint_thread(thread_id)
        if self.shared is not None:
            self.shared.purge_user(user_id)
        try:
            self.db.add_audit("system", "purge_user_data", user_id, result)
        except Exception:  # noqa: BLE001
            pass
        return result

    def export_snapshot(self) -> dict[str, Any]:
        """Export all business tables for backup/restore across cold starts."""
        snapshot = self.db.export_snapshot()
        try:
            self.db.add_audit("system", "export_snapshot", None, {"tables": list(snapshot)})
        except Exception:  # noqa: BLE001
            pass
        return snapshot

    def import_snapshot(self, snapshot: dict[str, Any]) -> dict[str, int]:
        counts = self.db.import_snapshot(snapshot)
        try:
            self.db.add_audit("system", "import_snapshot", None, counts)
        except Exception:  # noqa: BLE001
            pass
        return counts

    def delete_task(self, task_id: str) -> int:
        task = self.db.get_task(task_id)
        removed = self.db.delete_task_data(task_id)
        if task is not None:
            self._delete_checkpoint_thread(task.thread_id)
        if self.shared is not None:
            self.shared.delete_task(task_id)
        return removed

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
        if self.settings.api_key or self.settings.api_keys:
            return "api_key"
        return "accounts" if self.db.count_accounts() else "demo"

    # -------------------------------------------------------------- accounts
    def account_profiles(self) -> list[dict[str, Any]]:
        """The synthetic customers a new account may claim.

        Only the four fictional profiles are offered, so a signed-in person sees
        a real invoice history instead of an empty account.
        """
        claimed = self.db.claimed_customers()
        profiles = []
        for customer_id, customer in self.toolbox.customers.items():
            profiles.append(
                {
                    "customer_id": customer_id,
                    "name": str(customer.get("name") or customer_id),
                    "plan": str(customer.get("plan") or ""),
                    "available": customer_id not in claimed,
                }
            )
        return sorted(profiles, key=lambda item: item["customer_id"])

    @staticmethod
    def _public_account(record: dict[str, Any]) -> dict[str, Any]:
        """Never return the stored hash to a caller."""
        return {
            "user_id": record.get("user_id"),
            "email": record.get("email"),
            "display_name": record.get("display_name"),
            "customer_id": record.get("customer_id"),
            "role": record.get("role", "admin"),
            "created_at": record.get("created_at"),
            "last_login_at": record.get("last_login_at"),
        }

    def _issue_session(self, record: dict[str, Any]) -> tuple[dict[str, Any], str, int]:
        token, expires = self.sessions.issue(
            user_id=str(record["user_id"]), role=str(record.get("role") or "admin")
        )
        return self._public_account(record), token, expires

    def sign_up(
        self,
        *,
        email: str,
        password: str,
        display_name: str,
        customer_id: str,
        now: str | None = None,
    ) -> tuple[dict[str, Any], str, int]:
        if not self.settings.accounts_enabled:
            raise ConflictError("Accounts are turned off on this deployment.")
        email = normalize_email(email)
        customer = self.toolbox.customers.get(customer_id)
        if customer is None:
            raise NotFoundError("That sample customer does not exist.")
        if customer_id in self.db.claimed_customers():
            raise ConflictError(
                "That sample customer is already linked to an account. Pick another one."
            )
        if self.db.get_account_by_email(email) is not None:
            raise ConflictError("An account with that email already exists.")
        try:
            record = self.db.create_account(
                user_id=stable_id("acct", email),
                email=email,
                display_name=display_name.strip() or email.split("@")[0],
                password_hash=hash_password(password),
                customer_id=customer_id,
                role="admin",
                now=now,
            )
        except AccountExistsError as exc:
            # A racing sign-up can still lose the unique constraint.
            raise ConflictError(exc.message) from exc
        return self._issue_session(record)

    def sign_in(
        self, *, email: str, password: str, now: str | None = None
    ) -> tuple[dict[str, Any], str, int]:
        if not self.settings.accounts_enabled:
            raise ConflictError("Accounts are turned off on this deployment.")
        record = self.db.get_account_by_email(normalize_email(email))
        # Verify against a dummy digest when the email is unknown so a wrong
        # email and a wrong password take the same time to answer.
        stored = record["password_hash"] if record else hash_password("placeholder-value")
        if not verify_password(password, stored) or record is None:
            raise InvalidCredentials("Email or password is not correct.")
        self.db.touch_account_login(str(record["user_id"]), now=now)
        record = self.db.get_account(str(record["user_id"])) or record
        return self._issue_session(record)

    def account_from_token(self, token: str) -> dict[str, Any] | None:
        """Resolve a bearer token to the current account row, or ``None``."""
        payload = self.sessions.verify(token or "")
        if payload is None:
            return None
        record = self.db.get_account(str(payload.get("sub") or ""))
        return self._public_account(record) if record else None

    def persistence_mode(self) -> str:
        """How long a saved request survives, in plain terms for the console."""
        if self.shared is not None:
            return "shared"
        return "ephemeral" if self.settings.serverless else "local"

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
            "checkpointer": self.checkpointer_backend,
            "checkpointer_healthy": checkpointer_ok,
            "queue_backend": self.settings.queue_backend,
            "queue_pending": counts.get("pending", 0),
            "queue_running": counts.get("running", 0),
            "queue_stale": stale,
            "memory_facts": memory_facts,
            "serverless": self.settings.serverless,
            "shared_store": self.shared is not None,
            "persistence": self.persistence_mode(),
            "accounts": self.db.count_accounts(),
            "eval_providers": self.available_eval_providers(),
            "auth_mode": self.auth_mode(),
        }
