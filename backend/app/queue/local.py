"""SQLite-backed local queue and in-process worker.

This is a real durable queue for a single machine: jobs, attempts, retry
schedules, idempotency keys and dead letters all live in SQLite and survive
process restarts. It is deliberately simpler than Redis/Celery; the interface
is in ``base.JobQueue`` and a Celery adapter is provided for distributed use.
"""

from __future__ import annotations

import os
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta
from queue import Empty, Queue
from typing import Any

from ..config import Settings
from ..db import Database
from ..observability import get_logger, log_event
from ..schemas import JobRecord
from ..utils import stable_id, utcnow
from .base import JobHandler, JobQueue

logger = get_logger(__name__)


class SQLiteJobQueue(JobQueue):
    def __init__(self, db: Database, settings: Settings):
        self.db = db
        self.settings = settings

    def enqueue(
        self,
        *,
        idempotency_key: str,
        job_type: str,
        payload: dict[str, Any],
        max_attempts: int | None = None,
    ) -> tuple[JobRecord, bool]:
        key = idempotency_key.strip()
        if not key:
            raise ValueError("idempotency_key must not be empty")
        job_id = stable_id("job", key)
        return self.db.enqueue_job(
            job_id=job_id,
            idempotency_key=key,
            job_type=job_type,
            payload=payload,
            max_attempts=max_attempts or self.settings.queue_max_attempts,
        )

    def get(self, job_id: str) -> JobRecord | None:
        return self.db.get_job(job_id)

    def list_jobs(
        self, status: str | None = None, limit: int = 100, include_history: bool = False
    ) -> list[JobRecord]:
        return self.db.list_jobs(status=status, limit=limit, include_history=include_history)

    def claim_due(self, now: str | None = None) -> tuple[JobRecord, int] | None:
        return self.db.claim_due_job(
            now,
            worker_id=f"local:{os.getpid()}",
            lease_seconds=self.settings.queue_lease_seconds,
        )

    def heartbeat(self, job_id: str, attempt_number: int) -> bool:
        return self.db.heartbeat_job(
            job_id, attempt_number, self.settings.queue_lease_seconds
        )

    def complete(
        self, job_id: str, attempt_number: int, result: dict[str, Any]
    ) -> JobRecord:
        return self.db.complete_job(job_id, attempt_number, result)

    def fail(
        self, job_id: str, attempt_number: int, error: str, retry_delay_seconds: float
    ) -> JobRecord:
        return self.db.fail_job(job_id, attempt_number, error, retry_delay_seconds)


@dataclass
class JobRun:
    job: JobRecord
    attempt_number: int
    outcome: str
    error: str | None = None
    result: dict[str, Any] | None = None


class LocalJobWorker:
    def __init__(
        self,
        queue: SQLiteJobQueue,
        handlers: dict[str, JobHandler],
        settings: Settings,
        clock: Any = utcnow,
    ):
        self.queue = queue
        self.handlers = dict(handlers)
        self.settings = settings
        self.clock = clock

    def register(self, job_type: str, handler: JobHandler) -> None:
        self.handlers[job_type] = handler

    def _retry_delay(self, attempt_number: int) -> float:
        delay = self.settings.queue_backoff_base_seconds * (2 ** max(attempt_number - 1, 0))
        return min(delay, self.settings.queue_backoff_cap_seconds)

    def _run_handler(self, handler: JobHandler, job: JobRecord, attempt_number: int) -> Any:
        """Run a handler under ``queue_handler_timeout_seconds``.

        A hung handler would otherwise keep its own heartbeat alive forever and
        hold the job in ``running`` until the process dies. The handler runs on a
        daemon thread so a timeout can release the job (and let the retry or
        dead-letter path proceed); Python cannot forcibly stop the thread, so a
        side-effectful handler must still be idempotent.
        """
        timeout = self.settings.queue_handler_timeout_seconds
        outcome: Queue = Queue(maxsize=1)

        def _target() -> None:
            try:
                outcome.put(("ok", handler(job.payload, attempt_number)))
            except BaseException as exc:  # noqa: BLE001 - re-raised by the caller
                outcome.put(("error", exc))

        runner = threading.Thread(
            target=_target, name=f"job-handler-{job.job_id}", daemon=True
        )
        runner.start()
        try:
            kind, value = outcome.get(timeout=timeout)
        except Empty as exc:
            raise TimeoutError(
                f"Handler for {job.job_type!r} exceeded {timeout:g}s"
            ) from exc
        if kind == "error":
            raise value
        return value

    def run_once(self, now: datetime | None = None) -> JobRun | None:
        current = now or self.clock()
        claimed = self.queue.claim_due(current.isoformat(timespec="milliseconds"))
        if claimed is None:
            return None
        job, attempt_number = claimed
        handler = self.handlers.get(job.job_type)
        if handler is None:
            updated = self.queue.fail(
                job.job_id,
                attempt_number,
                f"No handler registered for job type {job.job_type!r}",
                0.0,
            )
            log_event(
                logger,
                "job_failed",
                "Job failed: no handler",
                task_id=job.job_id,
                worker=job.job_type,
            )
            return JobRun(updated, attempt_number, updated.status, updated.last_error)
        # Keep the lease alive while a long handler runs. Without this, another
        # worker could reclaim and run the same job after the lease expires.
        stop_heartbeat = threading.Event()
        lease_seconds = self.settings.queue_lease_seconds

        def _heartbeat() -> None:
            while not stop_heartbeat.wait(max(1.0, lease_seconds / 3)):
                try:
                    self.queue.heartbeat(job.job_id, attempt_number)
                except Exception:  # noqa: BLE001 - a heartbeat miss is not fatal
                    logger.warning(
                        "Job heartbeat failed", extra={"event": "job_heartbeat_error"}
                    )

        heartbeat_thread = threading.Thread(target=_heartbeat, daemon=True)
        heartbeat_thread.start()
        try:
            result = self._run_handler(handler, job, attempt_number)
            if not isinstance(result, dict):
                result = {"result": result}
            updated = self.queue.complete(job.job_id, attempt_number, result)
            log_event(
                logger,
                "job_succeeded",
                "Job succeeded",
                task_id=job.job_id,
                worker=job.job_type,
                step=attempt_number,
            )
            return JobRun(updated, attempt_number, updated.status, None, result)
        except Exception as exc:  # noqa: BLE001 - failures are data for the queue
            error = f"{type(exc).__name__}: {exc}"
            delay = self._retry_delay(attempt_number)
            updated = self.queue.fail(job.job_id, attempt_number, error, delay)
            log_event(
                logger,
                "job_failed",
                "Job attempt failed",
                task_id=job.job_id,
                worker=job.job_type,
                step=attempt_number,
                level=30,
            )
            return JobRun(updated, attempt_number, updated.status, error)
        finally:
            stop_heartbeat.set()
            heartbeat_thread.join(timeout=1.0)

    def run_forever(self, stop_event: threading.Event) -> None:
        while not stop_event.is_set():
            try:
                run = self.run_once()
            except Exception:  # noqa: BLE001
                logger.exception("Queue worker loop error", extra={"event": "queue_loop_error"})
                run = None
            if run is None:
                stop_event.wait(self.settings.queue_poll_interval_seconds)
            else:
                stop_event.wait(0.05)


class ManualClock:
    """Deterministic clock for demos/tests of backoff schedules."""

    def __init__(self, start: datetime | None = None):
        self.current = start or utcnow()

    def __call__(self) -> datetime:
        return self.current

    def advance(self, seconds: float) -> datetime:
        self.current = self.current + timedelta(seconds=seconds)
        return self.current

    def iso(self) -> str:
        return self.current.isoformat(timespec="milliseconds")
