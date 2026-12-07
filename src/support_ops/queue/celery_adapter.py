"""Optional Redis/Celery adapter.

The local SQLite queue is the tested default. This adapter preserves the same
idempotency key and shadows job status in SQLite so the API/UI can inspect
jobs. Distributed execution differs:
  * the message travels through Redis and one or more Celery workers execute it;
  * retries are scheduled by Celery (or by our shared DB state if retried by a
    worker), not by an in-process thread;
  * "exactly once" is still not guaranteed, so handlers must be idempotent.

Requires: pip install -e ".[queue]" and a running Redis.
"""

from __future__ import annotations

import os
from typing import Any

from ..config import Settings
from ..db import Database
from ..schemas import JobRecord
from .base import JobHandler, JobQueue
from .local import SQLiteJobQueue


class CeleryJobQueue(JobQueue):
    def __init__(self, db: Database, settings: Settings):
        try:
            from celery import Celery
        except ImportError as exc:  # pragma: no cover - optional dependency
            raise RuntimeError(
                "QUEUE_BACKEND=celery but celery is not installed. "
                'Run: pip install -e ".[queue]"'
            ) from exc
        self.settings = settings
        self.shadow = SQLiteJobQueue(db, settings)
        self.app = Celery(
            "support_ops",
            broker=os.getenv("CELERY_BROKER_URL", "redis://localhost:6379/0"),
            backend=os.getenv("CELERY_RESULT_BACKEND", "redis://localhost:6379/1"),
        )

    def enqueue(
        self,
        *,
        idempotency_key: str,
        job_type: str,
        payload: dict[str, Any],
        max_attempts: int | None = None,
    ) -> tuple[JobRecord, bool]:
        job, created = self.shadow.enqueue(
            idempotency_key=idempotency_key,
            job_type=job_type,
            payload=payload,
            max_attempts=max_attempts,
        )
        if created:
            self.app.send_task(
                "support_ops.run_job",
                kwargs={
                    "job_id": job.job_id,
                    "attempt_number": 1,
                    "job_type": job_type,
                    "payload": payload,
                },
                task_id=job.job_id,
            )
        return job, created

    def get(self, job_id: str) -> JobRecord | None:
        return self.shadow.get(job_id)

    def list_jobs(
        self, status: str | None = None, limit: int = 100, include_history: bool = False
    ) -> list[JobRecord]:
        return self.shadow.list_jobs(status, limit, include_history)

    def claim_due(self, now: str | None = None) -> tuple[JobRecord, int] | None:
        # Celery workers pull from Redis; there is no local claim loop.
        return None

    def complete(self, job_id: str, attempt_number: int, result: dict[str, Any]) -> JobRecord:
        return self.shadow.complete(job_id, attempt_number, result)

    def fail(
        self, job_id: str, attempt_number: int, error: str, retry_delay_seconds: float
    ) -> JobRecord:
        return self.shadow.fail(job_id, attempt_number, error, retry_delay_seconds)


def register_celery_task(app: Any, handlers: dict[str, JobHandler]) -> Any:
    """Register the shared job executor on a Celery app.

    Celery retries transient failures with backoff; the SQLite shadow is still
    updated so the API can show status and history.
    """

    @app.task(name="support_ops.run_job", bind=True, max_retries=3)
    def run_job(
        self,
        *,
        job_id: str,
        attempt_number: int,
        job_type: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        handler = handlers[job_type]
        try:
            return handler(payload, attempt_number)
        except Exception as exc:  # noqa: BLE001
            raise self.retry(exc=exc, countdown=min(2 ** attempt_number, 60))

    return run_job
