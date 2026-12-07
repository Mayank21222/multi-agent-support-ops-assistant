"""Durable queue: idempotency, retries, backoff and dead-lettering."""

from __future__ import annotations

from datetime import datetime

import pytest

from support_ops.config import Settings
from support_ops.runtime import Runtime
from support_ops.utils import utcnow


def make_runtime(tmp_path, **overrides) -> Runtime:
    values = dict(
        database_path=str(tmp_path / "queue.sqlite"),
        checkpoint_path=str(tmp_path / "cp.sqlite"),
        llm_provider="rulebased",
        queue_start_worker=False,
        queue_backoff_base_seconds=0.0,
    )
    values.update(overrides)
    settings = Settings(**values)
    return Runtime(settings, start_worker=False)


@pytest.fixture()
def queue_runtime(tmp_path):
    rt = make_runtime(tmp_path)
    try:
        yield rt
    finally:
        rt.close()


def drain(rt: Runtime) -> None:
    for _ in range(20):
        if not rt.run_due_jobs():
            break


def test_duplicate_idempotency_key_does_not_create_or_run_twice(queue_runtime):
    first, created_first = queue_runtime.enqueue_job(
        idempotency_key="order:42", job_type="demo_success", payload={"n": 1}
    )
    second, created_second = queue_runtime.enqueue_job(
        idempotency_key="order:42", job_type="demo_success", payload={"n": 2}
    )

    assert created_first is True
    assert created_second is False
    assert first.job_id == second.job_id

    drain(queue_runtime)
    jobs = queue_runtime.list_jobs()
    assert len(jobs) == 1
    assert jobs[0].status == "succeeded"


def test_transient_failure_retries_then_succeeds(queue_runtime):
    job, _ = queue_runtime.enqueue_job(
        idempotency_key="flaky:1", job_type="demo_flaky", payload={}
    )
    drain(queue_runtime)

    finished = queue_runtime.get_job(job.job_id)
    assert finished is not None
    assert finished.status == "succeeded"
    assert finished.attempts == 3
    history = [attempt.status for attempt in finished.attempts_history]
    assert history == ["failed", "failed", "succeeded"]


def test_permanent_failure_reaches_dead_letter(queue_runtime):
    job, _ = queue_runtime.enqueue_job(
        idempotency_key="dead:1", job_type="demo_permanent_failure", payload={}
    )
    drain(queue_runtime)

    finished = queue_runtime.get_job(job.job_id)
    assert finished is not None
    assert finished.status == "dead_letter"
    assert finished.attempts == 3  # queue_max_attempts default
    assert finished.last_error and "simulated permanent" in finished.last_error


def test_max_attempts_is_respected(tmp_path):
    rt = make_runtime(tmp_path, queue_max_attempts=2)
    try:
        job, _ = rt.enqueue_job(
            idempotency_key="dead:2", job_type="demo_permanent_failure", payload={}
        )
        drain(rt)
        finished = rt.get_job(job.job_id)
        assert finished is not None
        assert finished.status == "dead_letter"
        assert finished.attempts == 2
    finally:
        rt.close()


def test_exponential_backoff_and_cap(tmp_path):
    rt = make_runtime(
        tmp_path,
        queue_backoff_base_seconds=2.0,
        queue_backoff_cap_seconds=5.0,
    )
    try:
        worker = rt.job_worker
        assert worker is not None
        assert [worker._retry_delay(n) for n in (1, 2, 3, 4, 5)] == [2.0, 4.0, 5.0, 5.0, 5.0]
    finally:
        rt.close()


def test_backoff_schedules_next_run_in_the_future(queue_runtime):
    job, _ = queue_runtime.enqueue_job(
        idempotency_key="backoff:1", job_type="demo_permanent_failure", payload={}
    )
    before = utcnow()
    queue_runtime.job_worker.run_once(now=before)  # type: ignore[union-attr]

    failed = queue_runtime.get_job(job.job_id)
    assert failed is not None and failed.status == "pending"
    next_run = datetime.fromisoformat(failed.next_run_at)
    assert next_run >= before


def test_missing_handler_dead_letters_safely(queue_runtime):
    job, _ = queue_runtime.enqueue_job(
        idempotency_key="missing:1", job_type="not_registered", payload={}
    )
    drain(queue_runtime)

    finished = queue_runtime.get_job(job.job_id)
    assert finished is not None
    assert finished.status == "dead_letter"
    assert "No handler registered" in (finished.last_error or "")


def test_requeue_dead_letter(tmp_path):
    rt = make_runtime(tmp_path, queue_max_attempts=1)
    try:
        job, _ = rt.enqueue_job(
            idempotency_key="requeue:1", job_type="demo_permanent_failure", payload={}
        )
        drain(rt)
        assert rt.get_job(job.job_id).status == "dead_letter"  # type: ignore[union-attr]
        rt.db.requeue_job(job.job_id)
        requeued = rt.get_job(job.job_id)
        assert requeued is not None
        assert requeued.status == "pending"
        assert requeued.attempts == 0
    finally:
        rt.close()
