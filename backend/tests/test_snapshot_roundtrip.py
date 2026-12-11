"""Backup and restore: a saved file must survive a cold start intact.

The hosted demo can lose its SQLite file between instances. `/admin/export`
plus `/admin/restore` is the no-database recovery path the console exposes as
**Save a copy** / **Restore a copy**, so it needs a test that actually wipes the
storage rather than only checking the JSON shape.
"""

from __future__ import annotations

import pytest

from app.config import Settings
from app.runtime import Runtime

LOW = "Please refund ₹40 for invoice INV-1002 because I was overcharged."
HIGH = "Please refund ₹500 for invoice INV-1001 because I was double charged."


def _settings(tmp_path, name: str) -> Settings:
    return Settings(
        database_path=str(tmp_path / name / "db.sqlite"),
        checkpoint_path=str(tmp_path / name / "cp.sqlite"),
        llm_provider="rulebased",
        queue_start_worker=False,
        enable_chroma=False,
    )


def test_export_wipe_restore_keeps_the_request_and_reply(tmp_path):
    first = Runtime(_settings(tmp_path, "first"), start_worker=False)
    try:
        created = first.run_task(user_id="cust_001", message=LOW)
        assert created.status.value == "completed"
        refunds_before = len(first.db.list_refunds("cust_001"))
        assert refunds_before == 1
        snapshot = first.export_snapshot()
        assert len(snapshot["tasks"]) == 1
    finally:
        first.close()

    # A cold start: same code, brand-new empty storage.
    second = Runtime(_settings(tmp_path, "second"), start_worker=False)
    try:
        assert second.list_tasks() == []

        restored = second.import_snapshot(snapshot)
        assert restored["tasks"] == 1
        assert restored["refunds"] == 1

        again = second.get_task(created.task_id)
        assert again.status is created.status
        assert again.final_response == created.final_response
        assert again.final_response.strip(), "a restored request must keep its reply"
        # The question and answer stay together as a readable exchange even
        # though the checkpoint (where turns normally live) is gone.
        assert [turn["role"] for turn in again.conversation] == ["user", "assistant"]
        assert again.conversation[0]["content"] == created.request
        assert again.conversation[1]["content"] == created.final_response
        assert len(second.db.list_refunds("cust_001")) == refunds_before

        # Restoring the same file again is harmless, not a duplicate.
        second.import_snapshot(snapshot)
        assert len(second.list_tasks()) == 1
        assert len(second.db.list_refunds("cust_001")) == refunds_before
    finally:
        second.close()


def test_restored_pending_approval_can_still_be_decided(tmp_path):
    """A backup taken while a refund waits must remain decidable.

    The graph checkpoint is not part of the snapshot, so the restored approval
    has no paused workflow. The stored proposal has to carry the decision.
    """
    first = Runtime(_settings(tmp_path, "pending"), start_worker=False)
    try:
        paused = first.run_task(user_id="cust_001", message=HIGH)
        assert paused.status.value == "waiting_for_approval"
        approval_id = paused.approval.approval_id
        snapshot = first.export_snapshot()
    finally:
        first.close()

    second = Runtime(_settings(tmp_path, "pending-restored"), start_worker=False)
    try:
        second.import_snapshot(snapshot)
        restored = second.get_task(paused.task_id)
        assert restored.status.value == "waiting_for_approval"

        decided = second.decide_approval(
            approval_id, approve=True, decided_by="pytest-reviewer"
        )
        assert decided.status.value == "completed"
        assert decided.final_response.strip()
        assert len(second.db.list_refunds("cust_001")) == 1

        # A second decision is still refused rather than refunding twice.
        with pytest.raises(Exception):
            second.decide_approval(approval_id, approve=True, decided_by="pytest-reviewer")
        assert len(second.db.list_refunds("cust_001")) == 1
    finally:
        second.close()


def test_import_ignores_junk_and_unknown_tables(tmp_path):
    runtime = Runtime(_settings(tmp_path, "junk"), start_worker=False)
    try:
        restored = runtime.import_snapshot(
            {
                "tasks": "not-a-list",
                "not_a_table": [{"task_id": "task_0000000000000000"}],
                "approvals": [{"approval_id": None, "unexpected_column": 1}],
            }
        )
        assert restored["tasks"] == 0
        assert restored["not_a_table"] == 0
        # Unknown or unusable columns never reach SQL.
        assert runtime.list_tasks() == []
    finally:
        runtime.close()


def test_restored_approval_decides_once_through_the_api(tmp_path):
    """The console path, end to end: save, cold start, restore, approve once.

    The unit test above calls the runtime directly. The button in the console
    goes through HTTP, so this covers the same promise at that edge: the
    restored approval is listed, one decision completes it, and a second
    decision is refused instead of sending a second refund.
    """
    from fastapi.testclient import TestClient

    from app.main import create_app

    with TestClient(create_app(_settings(tmp_path, "api-first"))) as first:
        paused = first.post(
            "/tasks", json={"user_id": "cust_001", "message": HIGH}
        ).json()
        assert paused["status"] == "waiting_for_approval"
        snapshot = first.get("/admin/export").json()
        assert len(snapshot["refunds"]) == 0

    with TestClient(create_app(_settings(tmp_path, "api-restored"))) as second:
        assert second.get("/tasks").json() == []
        restored = second.post("/admin/restore", json={"snapshot": snapshot})
        assert restored.status_code == 200
        assert restored.json()["restored"]["tasks"] == 1

        waiting = second.get("/approvals/pending").json()
        assert [item["approval_id"] for item in waiting] == [
            paused["approval"]["approval_id"]
        ]

        decided = second.post(
            f"/approvals/{paused['approval']['approval_id']}/decision",
            json={"decision": "approve", "decided_by": "pytest-reviewer"},
        )
        assert decided.status_code == 200
        assert decided.json()["status"] == "completed"
        assert len(second.get("/admin/export").json()["refunds"]) == 1

        again = second.post(
            f"/approvals/{paused['approval']['approval_id']}/decision",
            json={"decision": "approve", "decided_by": "pytest-reviewer"},
        )
        assert again.status_code >= 400
        assert len(second.get("/admin/export").json()["refunds"]) == 1
