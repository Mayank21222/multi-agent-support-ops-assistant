"""Queue abstraction shared by the local SQLite queue and the Celery adapter."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable
from typing import Any

from ..schemas import JobRecord

JobHandler = Callable[[dict[str, Any], int], dict[str, Any]]


class JobQueue(ABC):
    @abstractmethod
    def enqueue(
        self,
        *,
        idempotency_key: str,
        job_type: str,
        payload: dict[str, Any],
        max_attempts: int | None = None,
    ) -> tuple[JobRecord, bool]:
        """Return ``(job, created)``. The same key must never create a second job."""

    @abstractmethod
    def get(self, job_id: str) -> JobRecord | None: ...

    @abstractmethod
    def list_jobs(
        self, status: str | None = None, limit: int = 100, include_history: bool = False
    ) -> list[JobRecord]: ...

    @abstractmethod
    def claim_due(self, now: str | None = None) -> tuple[JobRecord, int] | None: ...

    @abstractmethod
    def complete(
        self, job_id: str, attempt_number: int, result: dict[str, Any]
    ) -> JobRecord: ...

    @abstractmethod
    def fail(
        self, job_id: str, attempt_number: int, error: str, retry_delay_seconds: float
    ) -> JobRecord: ...
