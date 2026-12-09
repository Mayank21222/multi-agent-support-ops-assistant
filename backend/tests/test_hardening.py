"""Hardening mitigations: segregation of duties and snapshot backup/restore."""

from __future__ import annotations

import pytest

from app.runtime import ConflictError
from app.schemas import ApprovalStatus

HIGH = "Please refund ₹500 for invoice INV-1001 because I was double charged."


def test_requester_cannot_approve_own_refund(runtime):
    view = runtime.run_task(user_id="cust_001", message=HIGH)
    assert view.status.value == "waiting_for_approval"

    with pytest.raises(ConflictError):
        runtime.decide_approval(
            view.approval.approval_id, approve=True, decided_by="cust_001"
        )

    assert runtime.db.list_refunds("cust_001") == []
    assert runtime.db.get_approval(view.approval.approval_id).status is ApprovalStatus.PENDING


def test_requester_cannot_reject_own_refund(runtime):
    view = runtime.run_task(user_id="cust_001", message=HIGH)

    with pytest.raises(ConflictError):
        runtime.decide_approval(
            view.approval.approval_id, approve=False, decided_by="cust_001"
        )

    assert runtime.db.get_approval(view.approval.approval_id).status is ApprovalStatus.PENDING


def test_snapshot_round_trip_preserves_data(runtime, tmp_path):
    view = runtime.run_task(user_id="cust_001", message=HIGH)
    runtime.decide_approval(view.approval.approval_id, approve=True, decided_by="pytest")

    snapshot = runtime.export_snapshot()
    assert "tasks" in snapshot
    assert any(t["task_id"] == view.task_id for t in snapshot["tasks"])

    from app.config import Settings
    from app.runtime import Runtime

    settings = Settings(
        database_path=str(tmp_path / "restore.db"),
        checkpoint_path=str(tmp_path / "restore-cp.sqlite"),
        llm_provider="rulebased",
        queue_start_worker=False,
    )
    restored = Runtime(settings, start_worker=False)
    try:
        counts = restored.import_snapshot(snapshot)
        assert counts.get("tasks", 0) >= 1
        task = restored.db.get_task(view.task_id)
        assert task is not None
        assert task.status.value == "completed"
        refunds = restored.db.list_refunds("cust_001")
        assert len(refunds) == 1
    finally:
        restored.close()


def test_snapshot_restore_ignores_unknown_columns(runtime):
    view = runtime.run_task(user_id="cust_001", message=HIGH)
    # A crafted key must not become a SQL identifier or a real column, while
    # the real columns in the same row still import normally.
    row = {
        "key": "restore_probe",
        "value": "ok",
        "updated_at": "2026-12-09T00:00:00+00:00",
        "id) SELECT 1; --": "x",
        "not_a_real_column": "x",
    }

    counts = runtime.import_snapshot({"app_meta": [row]})

    assert counts["app_meta"] == 1
    assert runtime.db.get_meta("restore_probe") == "ok"
    assert runtime.db.get_task(view.task_id) is not None


def test_snapshot_restore_counts_only_inserted_rows(runtime):
    runtime.run_task(user_id="cust_001", message=HIGH)
    snapshot = runtime.export_snapshot()

    first = runtime.import_snapshot(snapshot)
    second = runtime.import_snapshot(snapshot)

    assert first["tasks"] == 0  # nothing new: rows exported from this database
    assert second["tasks"] == 0


def test_approval_secret_is_shared_across_instances(tmp_path):
    """Serverless instances each have their own /tmp database.

    The recovery token must still verify on the instance that receives the
    decision, so the fallback key cannot come from the per-instance database.
    """
    from app.config import Settings
    from app.runtime import Runtime

    def make(name: str) -> Runtime:
        return Runtime(
            Settings(
                database_path=str(tmp_path / name / "db.sqlite"),
                checkpoint_path=str(tmp_path / name / "cp.sqlite"),
                llm_provider="rulebased",
                queue_start_worker=False,
                gemini_api_key="test-gemini-key",
            ),
            start_worker=False,
        )

    first, second = make("first"), make("second")
    try:
        secret = first._approval_secret()
        assert secret == second._approval_secret()
        # It is derived, not the provider key itself.
        assert secret != "test-gemini-key"
    finally:
        first.close()
        second.close()


def test_db_integrity_check_passes_on_fresh_db(tmp_path):
    from app.config import Settings
    from app.db import Database

    settings = Settings(
        database_path=str(tmp_path / "integrity.db"),
        checkpoint_path=str(tmp_path / "cp.sqlite"),
        llm_provider="rulebased",
        queue_start_worker=False,
    )
    db = Database(settings.database_file)
    with db._connect() as conn:
        row = conn.execute("PRAGMA integrity_check").fetchone()
        assert str(row[0]).lower() == "ok"


def test_audit_events_recorded(runtime):
    view = runtime.run_task(user_id="cust_001", message=HIGH)
    runtime.decide_approval(view.approval.approval_id, approve=True, decided_by="pytest")
    audit = runtime.db.list_audit(limit=50)
    actions = [a["action"] for a in audit]
    assert "approval_decision" in actions
