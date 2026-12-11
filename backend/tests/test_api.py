"""HTTP contract tests for the FastAPI surface."""

from __future__ import annotations


def test_health(client):
    response = client.get("/health")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["provider"] == "rulebased"
    assert body["checkpointer"] == "sqlite"


def test_create_task_and_read_history(client):
    response = client.post(
        "/tasks",
        json={"user_id": "cust_001", "message": "The mobile app crashes when I open sync."},
    )
    assert response.status_code == 200
    task = response.json()
    assert task["status"] == "completed"
    assert task["route"] == "technical_worker"

    detail = client.get(f"/tasks/{task['task_id']}")
    assert detail.status_code == 200
    history = client.get(f"/tasks/{task['task_id']}/history")
    assert history.status_code == 200
    body = history.json()
    assert body["events"]
    assert body["route_history"][0]["action"] == "technical_worker"


def test_unknown_task_returns_404(client):
    assert client.get("/tasks/task_missing").status_code == 404
    assert client.get("/tasks/task_missing/history").status_code == 404


def test_approval_endpoint(client):
    created = client.post(
        "/tasks",
        json={
            "user_id": "cust_001",
            "message": "Please refund ₹500 for invoice INV-1001 because I was double charged.",
        },
    ).json()
    approval_id = created["approval"]["approval_id"]
    assert created["status"] == "waiting_for_approval"
    assert len(client.get("/approvals/pending").json()) == 1

    decided = client.post(
        f"/approvals/{approval_id}/decision",
        json={"decision": "approve", "decided_by": "api-test", "note": "ok"},
    )
    assert decided.status_code == 200
    assert decided.json()["status"] == "completed"

    again = client.post(
        f"/approvals/{approval_id}/decision",
        json={"decision": "approve", "decided_by": "api-test"},
    )
    assert again.status_code == 409


def test_clarification_continue_endpoint(client):
    paused = client.post(
        "/tasks", json={"user_id": "cust_001", "message": "It doesn't work, please fix it."}
    ).json()
    assert paused["status"] == "waiting_for_clarification"

    resumed = client.post(
        f"/tasks/{paused['task_id']}/continue",
        json={
            "user_id": "cust_001",
            "message": "The iPhone app crashes on the sync screen.",
        },
    )
    assert resumed.status_code == 200
    assert resumed.json()["status"] == "completed"
    # The question and answer are separate turns, not one overwritten request.
    turns = resumed.json()["conversation"]
    assert [turn["role"] for turn in turns] == [
        "user",
        "assistant",
        "user",
        "assistant",
    ]
    assert turns[0]["content"] == "It doesn't work, please fix it."
    assert turns[2]["content"] == "The iPhone app crashes on the sync screen."
    assert turns[1]["kind"] == "waiting_for_clarification"


def test_general_question_is_answered_without_inventing_policy(client):
    answered = client.post(
        "/tasks",
        json={"user_id": "cust_001", "message": "What are your support hours?"},
    ).json()

    assert answered["status"] == "completed"
    assert answered["route"] == "respond"
    assert "don't have verified support hours" in answered["final_response"]
    assert answered["clarification_question"] is None

    # General queries are handled by the Support specialist, as the seven-step
    # workflow describes, and the trace shows that step.
    assert answered["worker"] == "support"
    nodes = [entry.get("node") for entry in answered["execution_log"]]
    assert "supervisor" in nodes and "support_worker" in nodes
    assert "billing_worker" not in nodes and "technical_worker" not in nodes
    # The source of the answer is recorded so the details can say where the
    # Support team's words came from.
    support_done = [
        entry
        for entry in answered["execution_log"]
        if entry.get("node") == "support_worker"
        and entry.get("event") == "worker_completed"
    ]
    assert support_done, "the support step must record its completion"
    assert "no support hours are published" in support_done[0]["data"]["source"]

    # "help" must not turn an unrelated request into a general-support answer.
    unrelated = client.post(
        "/tasks",
        json={"user_id": "cust_001", "message": "Help me write a poem about the sea."},
    ).json()
    assert unrelated["status"] == "out_of_scope"
    assert "outside this assistant's scope" in unrelated["final_response"]


def test_continue_requires_matching_user(client):
    paused = client.post(
        "/tasks", json={"user_id": "cust_001", "message": "It doesn't work, please fix it."}
    ).json()

    forbidden = client.post(
        f"/tasks/{paused['task_id']}/continue",
        json={"user_id": "cust_002", "message": "Give me another user's answer."},
    )
    assert forbidden.status_code == 403


def test_memory_endpoints(client):
    created = client.post(
        "/memory/cust_001",
        json={"key": "contact_preference", "value": "email", "category": "preference"},
    )
    assert created.status_code == 200
    facts = client.get("/memory/cust_001").json()
    assert any(fact["key"] == "contact_preference" for fact in facts)

    deleted = client.delete("/memory/cust_001")
    assert deleted.status_code == 200
    assert deleted.json()["deleted"] >= 1
    assert client.get("/memory/cust_001").json() == []


def test_job_endpoints_and_idempotency(client):
    first = client.post(
        "/jobs",
        json={"idempotency_key": "api:1", "job_type": "demo_success", "payload": {}},
    )
    assert first.status_code == 200
    assert first.json()["created"] is True
    job_id = first.json()["job"]["job_id"]

    second = client.post(
        "/jobs",
        json={"idempotency_key": "api:1", "job_type": "demo_success", "payload": {}},
    )
    assert second.json()["created"] is False
    assert second.json()["job"]["job_id"] == job_id

    runs = client.post("/jobs/run-due").json()
    assert runs["processed"] == 1
    assert client.get(f"/jobs/{job_id}").json()["status"] == "succeeded"
    assert client.get("/jobs/job_missing").status_code == 404


def test_validation_errors(client):
    assert client.post("/tasks", json={"user_id": "cust_001", "message": " "}).status_code == 422
    assert client.post("/tasks", json={"user_id": "bad id", "message": "hi"}).status_code == 422


def test_idempotency_header_returns_the_same_task(client):
    payload = {
        "user_id": "cust_001",
        "message": "The mobile app crashes when I open sync.",
    }
    headers = {"Idempotency-Key": "api-idempotency-1"}
    first = client.post("/tasks", json=payload, headers=headers)
    second = client.post("/tasks", json=payload, headers=headers)
    assert first.status_code == 200
    assert second.status_code == 200
    assert first.json()["task_id"] == second.json()["task_id"]


def test_api_key_roles_are_enforced(settings):
    from fastapi.testclient import TestClient

    from app.main import create_app

    settings.api_keys = "admin-key:admin,review-key:reviewer"
    app = create_app(settings)
    with TestClient(app) as client:
        assert client.get("/health").status_code == 200
        assert client.get("/tasks").status_code == 401
        assert client.get("/tasks", headers={"X-API-Key": "wrong"}).status_code == 401

        reviewer = {"X-API-Key": "review-key"}
        assert client.get("/approvals", headers=reviewer).status_code == 200
        forbidden = client.delete("/memory/cust_001", headers=reviewer)
        assert forbidden.status_code == 403

        admin = {"X-API-Key": "admin-key"}
        assert client.delete("/memory/cust_001", headers=admin).status_code == 200
        assert client.get("/metrics", headers=admin).status_code == 200


def test_evaluate_endpoint_returns_real_report(client):
    response = client.post("/evaluate", json={"provider": "rulebased", "limit": 5})
    assert response.status_code == 200
    body = response.json()
    assert body["provider_used"] == "rulebased"
    assert body["is_llm_evaluation"] is False
    assert body["dataset_task_count"] == 5
    assert body["metrics"]["routing_accuracy"] is not None
    assert body["report_paths"]["markdown"]
