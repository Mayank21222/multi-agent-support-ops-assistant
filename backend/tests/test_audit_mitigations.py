"""Regression tests for the no-account hardening audit.

Each test pins a mitigation that does not require a new external account or a
paid service: WAL-safe local backups, race-safe job enqueueing, response
headers, identity-scoped task reads, stricter reviewer identity checks and the
queue handler timeout.
"""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path

import pytest

from app.config import Settings
from app.db import Database
from app.queue.local import LocalJobWorker, SQLiteJobQueue
from app.runtime import ConflictError

HIGH = "Please refund ₹500 for invoice INV-1001 because I was double charged."
TECHNICAL = "The mobile app crashes every time I open the sync screen."
UNSURE = "It doesn't work, please fix it."


def test_api_sets_security_headers(client):
    response = client.get("/health")
    assert response.status_code == 200
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["x-frame-options"] == "DENY"
    assert response.headers["referrer-policy"] == "no-referrer"
    assert response.headers["cache-control"] == "no-store"
    assert "camera=()" in response.headers["permissions-policy"]
    assert "frame-ancestors 'none'" in response.headers["content-security-policy"]


def test_unauthenticated_error_also_gets_security_headers(tmp_path):
    from fastapi.testclient import TestClient

    from app.main import create_app

    settings = Settings(
        database_path=str(tmp_path / "auth.sqlite"),
        checkpoint_path=str(tmp_path / "auth-cp.sqlite"),
        reports_path=str(tmp_path / "reports"),
        llm_provider="rulebased",
        queue_start_worker=False,
        api_key="secret",
    )
    with TestClient(create_app(settings)) as auth_client:
        response = auth_client.get("/tasks")
    assert response.status_code == 401
    assert response.headers["x-content-type-options"] == "nosniff"


def test_task_read_is_scoped_when_identity_header_is_supplied(client):
    created = client.post(
        "/tasks", json={"user_id": "cust_001", "message": TECHNICAL}
    )
    assert created.status_code == 200
    task_id = created.json()["task_id"]

    # No header keeps the console's permissive demo behaviour.
    assert client.get(f"/tasks/{task_id}").status_code == 200
    assert (
        client.get(f"/tasks/{task_id}", headers={"X-User-Id": "cust_001"}).status_code
        == 200
    )
    # Supplying a different identity must not reveal another customer's task.
    other = client.get(f"/tasks/{task_id}", headers={"X-User-Id": "cust_002"})
    assert other.status_code == 404
    history = client.get(
        f"/tasks/{task_id}/history", headers={"X-User-Id": "cust_002"}
    )
    assert history.status_code == 404


def test_approval_lists_are_scoped_when_identity_header_is_supplied(client):
    created = client.post("/tasks", json={"user_id": "cust_001", "message": HIGH})
    approval_id = created.json()["approval"]["approval_id"]

    # With no header the console still sees the shared reviewer queue.
    all_pending = client.get("/approvals/pending").json()
    assert any(item["approval_id"] == approval_id for item in all_pending)

    # An opted-in identity only sees its own rows.
    assert client.get("/approvals/pending", headers={"X-User-Id": "cust_002"}).json() == []
    assert client.get("/approvals", headers={"X-User-Id": "cust_002"}).json() == []
    mine = client.get("/approvals/pending", headers={"X-User-Id": "cust_001"}).json()
    assert any(item["approval_id"] == approval_id for item in mine)


def test_task_writes_reject_identity_mismatch(client):
    blocked = client.post(
        "/tasks",
        json={"user_id": "cust_001", "message": TECHNICAL},
        headers={"X-User-Id": "cust_002"},
    )
    assert blocked.status_code == 403

    created = client.post("/tasks", json={"user_id": "cust_001", "message": UNSURE})
    assert created.json()["status"] == "waiting_for_clarification"
    task_id = created.json()["task_id"]

    mismatched = client.post(
        f"/tasks/{task_id}/continue",
        json={"user_id": "cust_001", "message": "The sync screen crashes."},
        headers={"X-User-Id": "cust_002"},
    )
    assert mismatched.status_code == 404

    allowed = client.post(
        f"/tasks/{task_id}/continue",
        json={"user_id": "cust_001", "message": "The sync screen crashes."},
        headers={"X-User-Id": "cust_001"},
    )
    assert allowed.status_code == 200


def test_memory_is_scoped_when_identity_header_is_supplied(client):
    created = client.post(
        "/memory/cust_001", json={"key": "channel", "value": "email"}
    )
    assert created.status_code == 200

    assert client.get("/memory/cust_001").status_code == 200
    assert (
        client.get("/memory/cust_001", headers={"X-User-Id": "cust_002"}).status_code
        == 404
    )
    assert (
        client.delete("/memory/cust_001", headers={"X-User-Id": "cust_002"}).status_code
        == 404
    )
    assert (
        client.get("/memory/cust_001", headers={"X-User-Id": "cust_001"}).status_code
        == 200
    )


def test_identity_headers_are_ignored_when_api_keys_are_configured(tmp_path):
    from fastapi.testclient import TestClient

    from app.main import create_app

    settings = Settings(
        database_path=str(tmp_path / "keyed.sqlite"),
        checkpoint_path=str(tmp_path / "keyed-cp.sqlite"),
        reports_path=str(tmp_path / "reports"),
        llm_provider="rulebased",
        queue_start_worker=False,
        api_key="secret",
    )
    with TestClient(create_app(settings)) as auth_client:
        created = auth_client.post(
            "/tasks",
            json={"user_id": "cust_001", "message": TECHNICAL},
            headers={"X-API-Key": "secret"},
        )
        task_id = created.json()["task_id"]
        # A shared key is not a per-user identity, so a spoofed X-User-Id must
        # not narrow or widen what that key is already allowed to read.
        response = auth_client.get(
            f"/tasks/{task_id}",
            headers={"X-API-Key": "secret", "X-User-Id": "cust_002"},
        )
    assert response.status_code == 200


def test_blank_reviewer_name_is_rejected(client):
    created = client.post("/tasks", json={"user_id": "cust_001", "message": HIGH})
    approval_id = created.json()["approval"]["approval_id"]

    response = client.post(
        f"/approvals/{approval_id}/decision",
        json={"decision": "approve", "decided_by": "   "},
    )
    assert response.status_code == 422


def test_segregation_of_duties_normalises_identity(runtime):
    view = runtime.run_task(user_id="cust_001", message=HIGH)
    assert view.approval is not None

    with pytest.raises(ConflictError):
        runtime.decide_approval(
            view.approval.approval_id, approve=True, decided_by="Cust 001"
        )


def test_initialize_backup_includes_wal_content(tmp_path: Path):
    path = tmp_path / "wal.sqlite"
    Database(path)

    # Keep a writer connection open after committing: the newest row lives in
    # the WAL file, not the main database file.
    writer = sqlite3.connect(path)
    try:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute(
            "INSERT INTO app_meta (key, value, updated_at) VALUES (?, ?, ?)",
            ("wal-marker", "survives", "2026-01-01T00:00:00.000+00:00"),
        )
        writer.commit()

        # Constructing a second Database runs initialize(), which takes the
        # backup through the online backup API.
        Database(path)

        backup = path.with_suffix(path.suffix + ".bak")
        assert backup.exists()
        with sqlite3.connect(backup) as restored:
            row = restored.execute(
                "SELECT value FROM app_meta WHERE key='wal-marker'"
            ).fetchone()
        assert row is not None and row[0] == "survives"
    finally:
        writer.close()


def test_handler_timeout_releases_the_job(tmp_path: Path):
    settings = Settings(
        database_path=str(tmp_path / "queue.sqlite"),
        checkpoint_path=str(tmp_path / "queue-cp.sqlite"),
        reports_path=str(tmp_path / "reports"),
        llm_provider="rulebased",
        queue_start_worker=False,
        queue_handler_timeout_seconds=1,
    )
    database = Database(settings.database_file)
    queue = SQLiteJobQueue(database, settings)

    def slow_handler(payload: dict, attempt: int) -> dict:
        time.sleep(3)
        return {"ok": True}

    worker = LocalJobWorker(queue, {"slow": slow_handler}, settings)
    job, created = queue.enqueue(
        idempotency_key="timeout:1", job_type="slow", payload={}, max_attempts=1
    )
    assert created

    run = worker.run_once()
    assert run is not None
    assert run.job.job_id == job.job_id
    assert run.job.status == "dead_letter"
    assert "exceeded 1s" in (run.job.last_error or "")


def test_approval_decision_is_scoped_when_identity_header_is_supplied(client):
    created = client.post("/tasks", json={"user_id": "cust_001", "message": HIGH})
    approval_id = created.json()["approval"]["approval_id"]

    blocked = client.post(
        f"/approvals/{approval_id}/decision",
        json={"decision": "approve", "decided_by": "reviewer"},
        headers={"X-User-Id": "cust_002"},
    )
    # Another customer's approval is hidden, not merely forbidden.
    assert blocked.status_code == 404
    # The rejected attempt must not have consumed the decision.
    assert any(
        item["approval_id"] == approval_id
        for item in client.get("/approvals/pending").json()
    )

    allowed = client.post(
        f"/approvals/{approval_id}/decision",
        json={"decision": "approve", "decided_by": "reviewer"},
        headers={"X-User-Id": "cust_001"},
    )
    assert allowed.status_code == 200


def test_approval_replay_is_scoped_when_identity_header_is_supplied(client):
    created = client.post("/tasks", json={"user_id": "cust_001", "message": HIGH})
    token = created.json()["approval"]["resume_token"]
    assert token

    blocked = client.post(
        "/approvals/replay-decision",
        json={"token": token, "decision": "approve", "decided_by": "reviewer"},
        headers={"X-User-Id": "cust_002"},
    )
    assert blocked.status_code == 404

    allowed = client.post(
        "/approvals/replay-decision",
        json={"token": token, "decision": "approve", "decided_by": "reviewer"},
        headers={"X-User-Id": "cust_001"},
    )
    assert allowed.status_code == 200


def test_continuation_is_idempotent_with_an_idempotency_key(client):
    created = client.post("/tasks", json={"user_id": "cust_001", "message": UNSURE})
    assert created.json()["status"] == "waiting_for_clarification"
    task_id = created.json()["task_id"]

    headers = {"Idempotency-Key": "continue-once"}
    first = client.post(
        f"/tasks/{task_id}/continue",
        json={"user_id": "cust_001", "message": "The sync screen crashes."},
        headers=headers,
    )
    assert first.status_code == 200
    replay = client.post(
        f"/tasks/{task_id}/continue",
        json={"user_id": "cust_001", "message": "The sync screen crashes."},
        headers=headers,
    )
    assert replay.status_code == 200
    assert replay.json()["task_id"] == task_id

    history = client.get(f"/tasks/{task_id}/history").json()
    continued = [e for e in history["events"] if e["event"] == "task_continued"]
    assert len(continued) == 1


def test_continuation_keys_do_not_collide_between_customers(client):
    first = client.post("/tasks", json={"user_id": "cust_001", "message": UNSURE})
    second = client.post("/tasks", json={"user_id": "cust_002", "message": UNSURE})
    assert first.json()["status"] == "waiting_for_clarification"
    assert second.json()["status"] == "waiting_for_clarification"

    headers = {"Idempotency-Key": "same-key"}
    one = client.post(
        f"/tasks/{first.json()['task_id']}/continue",
        json={"user_id": "cust_001", "message": "The sync screen crashes."},
        headers=headers,
    )
    two = client.post(
        f"/tasks/{second.json()['task_id']}/continue",
        json={"user_id": "cust_002", "message": "The sync screen crashes."},
        headers=headers,
    )
    assert one.status_code == 200
    assert two.status_code == 200
    assert one.json()["task_id"] != two.json()["task_id"]


def test_purge_removes_conversation_checkpoints(runtime):
    view = runtime.run_task(user_id="cust_001", message=HIGH)
    config = {"configurable": {"thread_id": view.thread_id}}
    assert runtime.checkpointer.get_tuple(config) is not None

    runtime.purge_user_data("cust_001")

    assert runtime.checkpointer.get_tuple(config) is None
    assert runtime.db.get_task(view.task_id) is None


def test_snapshot_includes_the_audit_trail(runtime):
    runtime.db.add_audit("tester", "checked", None, {"ok": True})
    snapshot = runtime.export_snapshot()
    assert "audit_events" in snapshot
    assert any(row["action"] == "checked" for row in snapshot["audit_events"])


def test_metrics_can_be_disabled(tmp_path):
    from fastapi.testclient import TestClient

    from app.main import create_app

    settings = Settings(
        database_path=str(tmp_path / "metrics.sqlite"),
        checkpoint_path=str(tmp_path / "metrics-cp.sqlite"),
        reports_path=str(tmp_path / "reports"),
        llm_provider="rulebased",
        queue_start_worker=False,
        metrics_enabled=False,
    )
    with TestClient(create_app(settings)) as metrics_client:
        assert metrics_client.get("/metrics").status_code == 404


def test_health_and_docs_bypass_the_rate_limit(tmp_path):
    from fastapi.testclient import TestClient

    from app.main import create_app

    settings = Settings(
        database_path=str(tmp_path / "limit.sqlite"),
        checkpoint_path=str(tmp_path / "limit-cp.sqlite"),
        reports_path=str(tmp_path / "reports"),
        llm_provider="rulebased",
        queue_start_worker=False,
        rate_limit_per_minute=1,
    )
    with TestClient(create_app(settings)) as limited:
        assert limited.get("/tasks").status_code == 200
        assert limited.get("/tasks").status_code == 429
        # An orchestrator must not mistake a spent budget for a dead service.
        assert limited.get("/health").status_code == 200
        assert limited.get("/openapi.json").status_code == 200


def test_invalid_identity_header_is_ignored(client):
    created = client.post("/tasks", json={"user_id": "cust_001", "message": TECHNICAL})
    task_id = created.json()["task_id"]

    # A malformed header must fall back to the permissive demo console rather
    # than silently scoping reads to an attacker-chosen name.
    response = client.get(f"/tasks/{task_id}", headers={"X-User-Id": "bad user!"})
    assert response.status_code == 200


def test_rate_limit_is_shared_between_local_processes(tmp_path: Path):
    path = tmp_path / "shared-limit.sqlite"
    first = Database(path)
    second = Database(path)

    # Two Database objects model two worker processes over one file.
    assert first.hit_rate_limit("127.0.0.1", limit=1) is False
    assert second.hit_rate_limit("127.0.0.1", limit=1) is True
    # A different client keeps its own budget.
    assert second.hit_rate_limit("10.0.0.2", limit=1) is False


def test_expired_idempotency_keys_are_pruned_on_startup(tmp_path: Path):
    path = tmp_path / "prune.sqlite"
    Database(path)
    with sqlite3.connect(path) as conn:
        conn.execute(
            "INSERT INTO idempotency_keys (key, task_id, user_id, created_at)"
            " VALUES (?, ?, ?, ?)",
            ("cust_001\x1fold-key", "task_0000000000000000", "cust_001", "2020-01-01T00:00:00.000+00:00"),
        )
    reopened = Database(path)
    assert reopened.find_idempotency_task("cust_001", "old-key") is None


def test_overlong_retry_key_is_rejected(client):
    response = client.post(
        "/tasks",
        json={"user_id": "cust_001", "message": UNSURE},
        headers={"Idempotency-Key": "x" * 201},
    )
    assert response.status_code == 400
