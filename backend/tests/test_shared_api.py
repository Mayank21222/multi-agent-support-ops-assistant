"""HTTP-level shared-ledger tests across two FastAPI instances.

Runs only with a real Postgres (see test_shared_store.py for the container
command). Each app has its own SQLite files, exactly like two serverless
instances, and shares only the PostgreSQL ledger.
"""

from __future__ import annotations

import os

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.shared import SharedStore

URL = os.environ.get("TEST_SHARED_DATABASE_URL", "")
pytestmark = pytest.mark.skipif(not URL, reason="TEST_SHARED_DATABASE_URL is not set")

HIGH = "Please refund ₹500 for invoice INV-1001 because I was double charged."
SMALL = "Please refund ₹40 for invoice INV-1002 because I was overcharged."


def _settings(tmp_path, name: str, *, rate_limit: int = 180) -> Settings:
    return Settings(
        rate_limit_per_minute=rate_limit,
        database_path=str(tmp_path / f"{name}-api.sqlite"),
        checkpoint_path=str(tmp_path / f"{name}-api-cp.sqlite"),
        reports_path=str(tmp_path / f"{name}-api-reports"),
        llm_provider="rulebased",
        queue_start_worker=False,
        enable_chroma=False,
        log_json=False,
        shared_database_url=URL,
        shared_connect_timeout_seconds=3,
    )


@pytest.fixture(autouse=True)
def clean_shared():
    SharedStore(URL)._connect().close()
    import psycopg

    with psycopg.connect(URL, autocommit=True) as conn:
        conn.execute(
            "TRUNCATE shared_approvals, shared_idempotency, shared_tasks,"
            " shared_rate_limits"
        )
    yield


@pytest.fixture()
def apps(tmp_path):
    with (
        TestClient(create_app(_settings(tmp_path, "a"))) as first,
        TestClient(create_app(_settings(tmp_path, "b"))) as second,
    ):
        yield first, second


def test_pending_approval_created_on_a_is_visible_on_b(apps):
    first, second = apps
    created = first.post("/tasks", json={"user_id": "cust_001", "message": HIGH})
    assert created.status_code == 200, created.text
    approval = created.json()["approval"]

    listed = second.get("/approvals/pending")
    assert listed.status_code == 200
    seen = [item for item in listed.json() if item["approval_id"] == approval["approval_id"]]
    assert len(seen) == 1
    assert seen[0]["resume_token"]


def test_approval_created_on_a_can_be_rejected_through_b(apps):
    first, second = apps
    created = first.post("/tasks", json={"user_id": "cust_001", "message": HIGH}).json()
    approval_id = created["approval"]["approval_id"]

    token = next(
        item["resume_token"]
        for item in second.get("/approvals/pending").json()
        if item["approval_id"] == approval_id
    )
    decided = second.post(
        "/approvals/replay-decision",
        json={"token": token, "decision": "reject", "decided_by": "Reviewer"},
    )
    assert decided.status_code == 200, decided.text
    assert decided.json()["status"] == "rejected"

    # The originating instance must stop listing a decision made elsewhere.
    assert first.get("/approvals/pending").json() == []


def test_idempotent_post_returns_the_same_task_from_another_instance(apps):
    first, second = apps
    headers = {"Idempotency-Key": "api-shared-retry-1"}
    body = {"user_id": "cust_001", "message": SMALL}

    original = first.post("/tasks", json=body, headers=headers)
    retry = second.post("/tasks", json=body, headers=headers)

    assert original.status_code == 200
    assert retry.status_code == 200
    assert retry.json()["task_id"] == original.json()["task_id"]
    assert retry.json()["status"] == "completed"
    # The retry must not execute a second refund on the second instance.
    assert second.get("/approvals/pending").json() == []
    assert len(first.get("/tasks").json()) == 1


def test_health_reports_shared_store(apps):
    first, _ = apps
    health = first.get("/health").json()
    assert health["shared_store"] is True
    assert health["database"] is True
    assert health["checkpointer"] == "postgres"


def test_task_created_on_a_is_readable_on_b(apps):
    first, second = apps
    created = first.post("/tasks", json={"user_id": "cust_001", "message": SMALL})
    assert created.status_code == 200, created.text
    task_id = created.json()["task_id"]

    opened = second.get(f"/tasks/{task_id}")
    assert opened.status_code == 200, opened.text
    assert opened.json()["status"] == "completed"
    assert opened.json()["final_response"] == created.json()["final_response"]

    listed = second.get("/tasks")
    assert listed.status_code == 200
    assert [item["task_id"] for item in listed.json()] == [task_id]

    history = second.get(f"/tasks/{task_id}/history")
    assert history.status_code == 200
    assert history.json()["source"] == "shared_snapshot"
    assert history.json()["events"]
    assert "task_finished" in {
        item["event"] for item in history.json()["events"]
    }


def test_rate_limit_is_global_across_instances(tmp_path):
    with (
        TestClient(create_app(_settings(tmp_path, "a", rate_limit=2))) as first,
        TestClient(create_app(_settings(tmp_path, "b", rate_limit=2))) as second,
    ):
        # Use a metered route: health checks deliberately bypass the budget so
        # an orchestrator can still probe a service whose caller spent it.
        assert first.get("/approvals/pending").status_code == 200
        assert first.get("/approvals/pending").status_code == 200
        # A third request on the sibling must see the shared budget, not a
        # fresh per-process bucket.
        response = second.get("/approvals/pending")
        assert response.status_code == 429
        assert response.headers["retry-after"] == "60"


def test_expired_approval_is_not_listed_anywhere(apps):
    first, second = apps
    created = first.post("/tasks", json={"user_id": "cust_001", "message": HIGH})
    assert created.status_code == 200, created.text
    approval_id = created.json()["approval"]["approval_id"]

    # Force the approval past its deadline, then read it through the sibling.
    runtime = first.app.state.runtime if hasattr(first.app, "state") else None
    assert runtime is not None
    import sqlite3

    with sqlite3.connect(runtime.settings.database_path) as conn:
        conn.execute(
            "UPDATE approvals SET expires_at='2000-01-01T00:00:00+00:00'"
            " WHERE approval_id=?",
            (approval_id,),
        )

    # Reading through the instance that owns the row closes it and mirrors the
    # decision to the ledger; the sibling must then agree.
    assert first.get("/approvals/pending").json() == []
    assert second.get("/approvals/pending").json() == []
