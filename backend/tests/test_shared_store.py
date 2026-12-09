"""Integration tests for the optional PostgreSQL shared ledger.

These run only when TEST_SHARED_DATABASE_URL points at a reachable Postgres:

    docker run -d --name support-ops-pg -e POSTGRES_PASSWORD=test \
      -e POSTGRES_DB=shared -p 55432:5432 postgres:16-alpine
    TEST_SHARED_DATABASE_URL=postgresql://postgres:test@127.0.0.1:55432/shared \
      .venv/bin/python -m pytest tests/test_shared_store.py -q
"""

from __future__ import annotations

import os

import pytest

from app.config import Settings
from app.runtime import ConflictError, NotFoundError, Runtime
from app.schemas import ApprovalStatus, TaskStatus
from app.shared import SharedStore

URL = os.environ.get("TEST_SHARED_DATABASE_URL", "")
pytestmark = pytest.mark.skipif(not URL, reason="TEST_SHARED_DATABASE_URL is not set")

HIGH = "Please refund ₹500 for invoice INV-1001 because I was double charged."
SMALL = "Please refund ₹40 for invoice INV-1002 because I was overcharged."


def _connect():
    import psycopg

    return psycopg.connect(URL, autocommit=True)


@pytest.fixture(autouse=True)
def clean_shared():
    SharedStore(URL)._connect().close()  # create the tables if needed
    with _connect() as conn:
        conn.execute(
            "TRUNCATE shared_approvals, shared_idempotency, shared_tasks,"
            " shared_rate_limits"
        )
    yield


def _settings(tmp_path, name: str) -> Settings:
    return Settings(
        database_path=str(tmp_path / f"{name}.sqlite"),
        checkpoint_path=str(tmp_path / f"{name}-cp.sqlite"),
        reports_path=str(tmp_path / f"{name}-reports"),
        llm_provider="rulebased",
        queue_start_worker=False,
        enable_chroma=False,
        log_json=True,
        shared_database_url=URL,
        shared_connect_timeout_seconds=3,
    )


@pytest.fixture()
def runtimes(tmp_path):
    first = Runtime(_settings(tmp_path, "first"), start_worker=False)
    second = Runtime(_settings(tmp_path, "second"), start_worker=False)
    try:
        yield first, second
    finally:
        first.close()
        second.close()


def test_pending_approval_is_visible_on_another_instance(runtimes):
    first, second = runtimes
    view = first.run_task(user_id="cust_001", message=HIGH)
    assert view.status is TaskStatus.WAITING_FOR_APPROVAL

    seen = second.pending_approvals()
    assert [item.approval_id for item in seen] == [view.approval.approval_id]
    assert seen[0].resume_token


def test_decision_replayed_on_another_instance_hides_the_approval(runtimes):
    first, second = runtimes
    first.run_task(user_id="cust_001", message=HIGH)

    shared = second.pending_approvals()[0]
    replayed = second.replay_approval(
        shared.resume_token or "", approve=False, decided_by="Reviewer"
    )
    assert replayed.status is TaskStatus.REJECTED
    assert first.pending_approvals() == []
    assert second.pending_approvals() == []


def test_idempotent_retry_returns_the_original_task_without_rerunning(runtimes):
    first, second = runtimes
    original = first.run_task(
        user_id="cust_001", message=SMALL, idempotency_key="shared-retry-1"
    )

    retry = second.run_task(
        user_id="cust_001", message=SMALL, idempotency_key="shared-retry-1"
    )

    assert retry.task_id == original.task_id
    assert retry.status is TaskStatus.COMPLETED
    assert second.db.count_tasks() == 0
    assert first.db.list_refunds("cust_001")


def test_a_running_claim_blocks_a_second_instance(runtimes):
    first, _ = runtimes
    claim = first.shared.claim_idempotency(
        user_id="cust_001", key="shared-busy-1", task_id="task_owner", stale_seconds=120
    )
    assert claim and claim["state"] == "claimed"

    with pytest.raises(ConflictError):
        first.run_task(user_id="cust_001", message=SMALL, idempotency_key="shared-busy-1")


def test_stale_claim_can_be_taken_over(runtimes):
    first, second = runtimes
    first.shared.claim_idempotency(
        user_id="cust_001", key="shared-stale-1", task_id="task_old", stale_seconds=5
    )
    with _connect() as conn:
        conn.execute(
            "UPDATE shared_idempotency SET claimed_at = now() - interval '10 seconds'"
            " WHERE idempotency_key='shared-stale-1'"
        )

    claim = second.shared.claim_idempotency(
        user_id="cust_001", key="shared-stale-1", task_id="task_new", stale_seconds=5
    )
    assert claim and claim["state"] == "claimed"
    assert claim["task_id"] == "task_new"


def test_shared_flag_is_reported_in_health(runtimes):
    first, _ = runtimes
    assert first.health()["shared_store"] is True


def test_rate_limit_counter_is_shared(runtimes):
    first, second = runtimes
    assert first.shared.hit_rate_limit("203.0.113.9", limit=2) is False
    assert first.shared.hit_rate_limit("203.0.113.9", limit=2) is False
    # The sibling sees the same counter, so the combined third call is over.
    assert second.shared.hit_rate_limit("203.0.113.9", limit=2) is True
    # Another client keeps its own budget.
    assert second.shared.hit_rate_limit("203.0.113.10", limit=2) is False


def test_task_snapshot_is_readable_on_another_instance(runtimes):
    first, second = runtimes
    original = first.run_task(user_id="cust_001", message=SMALL)
    assert original.status is TaskStatus.COMPLETED
    assert second.db.count_tasks() == 0

    opened = second.get_task(original.task_id)
    assert opened.task_id == original.task_id
    assert opened.status is TaskStatus.COMPLETED
    assert opened.final_response == original.final_response

    listed = second.list_tasks(user_id="cust_001")
    assert [item.task_id for item in listed] == [original.task_id]

    history = second.get_history(original.task_id)
    assert history["source"] == "shared_snapshot"
    assert history["task"]["status"] == "completed"
    assert history["events"], "execution events must survive on the sibling"
    assert {item["event"] for item in history["events"]} >= {
        "task_created",
        "task_finished",
    }
    assert history["execution_log"] == original.execution_log


def test_expired_local_approval_is_closed_on_read(runtimes):
    first, second = runtimes
    view = first.run_task(user_id="cust_001", message=HIGH)
    approval_id = view.approval.approval_id

    import sqlite3

    with sqlite3.connect(first.settings.database_path) as conn:
        conn.execute(
            "UPDATE approvals SET expires_at='2000-01-01T00:00:00+00:00'"
            " WHERE approval_id=?",
            (approval_id,),
        )

    assert first.pending_approvals() == []
    assert first.db.get_approval(approval_id).status is ApprovalStatus.REJECTED
    # The decision hook mirrored the expiry, so a sibling instance agrees.
    assert second.pending_approvals() == []


def test_overdue_shared_approval_is_not_offered(runtimes):
    first, second = runtimes
    view = first.run_task(user_id="cust_001", message=HIGH)
    approval = view.approval.model_copy(
        update={"expires_at": "2000-01-01T00:00:00+00:00"}
    )
    first.shared.mirror_approval(approval)

    assert second.pending_approvals() == []
    with _connect() as conn:
        row = conn.execute(
            "SELECT status FROM shared_approvals WHERE approval_id=%s",
            (approval.approval_id,),
        ).fetchone()
    assert row[0] == "rejected"


def test_purge_removes_shared_task_snapshots(runtimes):
    first, second = runtimes
    original = first.run_task(user_id="cust_001", message=SMALL)
    assert second.get_task(original.task_id).task_id == original.task_id

    first.purge_user_data("cust_001")

    with pytest.raises(NotFoundError):
        second.get_task(original.task_id)
