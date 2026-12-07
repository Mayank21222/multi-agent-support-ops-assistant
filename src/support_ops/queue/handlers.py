"""Demo job handlers used by the UI, tests and the 60-second demo.

The handlers are intentionally small and honest: the "work" is a counter or a
deliberate exception. They demonstrate retry, backoff and dead-letter
behaviour without pretending to call a real external service.
"""

from __future__ import annotations

from typing import Any

from ..schemas import JobRecord
from .local import SQLiteJobQueue


def success(payload: dict[str, Any], attempt: int) -> dict[str, Any]:
    return {"ok": True, "attempt": attempt, "message": payload.get("message", "done")}


def fail_twice_then_succeed(payload: dict[str, Any], attempt: int) -> dict[str, Any]:
    if attempt < 3:
        raise RuntimeError("simulated transient upstream timeout")
    return {"ok": True, "attempt": attempt, "message": "succeeded on attempt 3"}


def always_fail(payload: dict[str, Any], attempt: int) -> dict[str, Any]:
    raise RuntimeError("simulated permanent upstream rejection")


def demo_handlers() -> dict[str, Any]:
    return {
        "demo_success": success,
        "demo_flaky": fail_twice_then_succeed,
        "demo_permanent_failure": always_fail,
    }


def enqueue_demo_jobs(queue: SQLiteJobQueue, *, prefix: str = "demo") -> list[JobRecord]:
    """Create the three demo jobs and prove the duplicate key is not re-created."""
    jobs = []
    jobs.append(
        queue.enqueue(
            idempotency_key=f"{prefix}:success:{prefix}",
            job_type="demo_success",
            payload={"message": "successful job"},
        )[0]
    )
    jobs.append(
        queue.enqueue(
            idempotency_key=f"{prefix}:flaky:{prefix}",
            job_type="demo_flaky",
            payload={"message": "flaky job"},
        )[0]
    )
    jobs.append(
        queue.enqueue(
            idempotency_key=f"{prefix}:dead:{prefix}",
            job_type="demo_permanent_failure",
            payload={"message": "permanent failure"},
        )[0]
    )
    # Same key: returns the existing job, created=False.
    queue.enqueue(
        idempotency_key=f"{prefix}:success:{prefix}",
        job_type="demo_success",
        payload={"message": "duplicate must not execute"},
    )
    return jobs
