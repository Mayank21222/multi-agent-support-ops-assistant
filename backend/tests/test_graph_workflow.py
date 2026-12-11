"""Supervisor routing, clarification, guardrails and safe failure tests."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.config import Settings
from app.runtime import Runtime
from app.schemas import TaskCreateRequest


@pytest.mark.parametrize(
    ("message", "route"),
    [
        ("I can't log in after the update. It says invalid password.", "technical_worker"),
        ("The mobile app crashes every time I open the sync screen.", "technical_worker"),
        ("Can you explain the charge on invoice INV-1002?", "billing_worker"),
        ("Please refund ₹40 for invoice INV-1002 because I was overcharged.", "billing_worker"),
        ("What's the weather in Mumbai tomorrow?", "respond"),
        ("It doesn't work, please fix it.", "technical_worker"),
    ],
)
def test_supervisor_routing(runtime, message, route):
    view = runtime.run_task(user_id="cust_001", message=message)
    history = runtime.get_history(view.task_id)
    # ``view.route`` is the final active route; route_history[0] is the
    # supervisor's handoff before a worker may ask for clarification.
    assert history["route_history"][0]["action"] == route
    assert view.worker in {None, "technical", "billing"}


def test_technical_task_completes_with_steps(runtime):
    view = runtime.run_task(
        user_id="cust_001", message="The mobile app crashes every time I open the sync screen."
    )

    assert view.status.value == "completed"
    assert view.worker == "technical"
    assert view.final_response
    assert view.step_count >= 3
    assert view.worker_results
    assert view.execution_log


def test_clarification_pauses_and_resumes(runtime):
    paused = runtime.run_task(user_id="cust_001", message="It doesn't work, please fix it.")
    assert paused.status.value == "waiting_for_clarification"
    assert paused.clarification_question
    assert paused.thread_id

    resumed = runtime.run_task(
        user_id="cust_001",
        message="The mobile app crashes when I open the sync screen. iPhone 15, app 4.2.",
        thread_id=paused.thread_id,
    )

    assert resumed.task_id == paused.task_id
    assert resumed.status.value == "completed"
    assert "Troubleshooting steps" in resumed.final_response
    # The answered question must not linger on the persisted task row.
    assert runtime.db.get_task(paused.task_id).clarification_question is None


def test_billing_clarification_keeps_the_original_refund_context(runtime):
    paused = runtime.run_task(
        user_id="cust_001", message="My order was delayed. Can I get a refund?"
    )
    assert paused.status.value == "waiting_for_clarification"

    resumed = runtime.run_task(
        user_id="cust_001",
        message="₹500 for invoice INV-1001",
        thread_id=paused.thread_id,
    )

    # The short answer has no refund words of its own; the original ask must
    # still reach the billing worker, and must remain in the saved request.
    assert resumed.task_id == paused.task_id
    assert resumed.status.value == "waiting_for_approval"
    assert resumed.approval is not None
    assert resumed.approval.amount_inr == 500
    assert "My order was delayed" in resumed.request


def test_continuing_unknown_thread_fails(runtime):
    from app.runtime import NotFoundError

    with pytest.raises(NotFoundError):
        runtime.run_task(user_id="cust_001", message="hello", thread_id="thread_missing")


def test_max_steps_is_enforced(tmp_path):
    settings = Settings(
        database_path=str(tmp_path / "db.sqlite"),
        checkpoint_path=str(tmp_path / "cp.sqlite"),
        llm_provider="rulebased",
        queue_start_worker=False,
        max_workflow_steps=2,
    )
    rt = Runtime(settings, start_worker=False)
    try:
        view = rt.run_task(
            user_id="cust_001",
            message="The mobile app crashes every time I open the sync screen.",
        )
        assert view.status.value == "max_steps_exceeded"
        assert "step" in view.final_response.lower()
    finally:
        rt.close()


def test_unknown_customer_fails_safely(runtime):
    view = runtime.run_task(
        user_id="cust_999",
        message="Please refund ₹40 for invoice INV-9999 because I was overcharged.",
    )

    assert view.status.value == "failed"
    assert runtime.db.list_refunds("cust_999") == []
    assert "refund" in view.final_response.lower()


def test_tool_failure_is_reported_not_faked(runtime):
    runtime.toolbox.set_failures({"troubleshoot"})
    view = runtime.run_task(
        user_id="cust_001", message="The mobile app crashes when I open the sync screen."
    )

    assert view.status.value == "failed"
    assert "could not" in view.final_response.lower() or "failed" in view.final_response.lower()


def test_refund_above_invoice_amount_fails_safely(runtime):
    view = runtime.run_task(
        user_id="cust_001", message="Please refund ₹5000 for invoice INV-1001."
    )

    assert view.status.value == "failed"
    assert runtime.db.list_refunds("cust_001") == []
    assert view.approval is None


def test_invalid_model_output_falls_back_to_deterministic_router(runtime):
    from app.provider import RoutingContext, RuleBasedProvider

    class BrokenProvider(RuleBasedProvider):
        name = "broken-model"

        def describe(self) -> str:
            return "broken provider for tests"

        def route(self, ctx: RoutingContext):
            return {"action": "billing_worker"}  # missing required fields

    runtime.deps.provider = BrokenProvider()
    runtime.provider = BrokenProvider()  # type: ignore[assignment]
    view = runtime.run_task(
        user_id="cust_001", message="The mobile app crashes when I open the sync screen."
    )

    assert view.status.value == "completed"
    assert view.route == "technical_worker"
    fallback_logs = [
        entry for entry in view.execution_log if entry.get("event") == "routing_fallback"
    ]
    assert fallback_logs


def test_invalid_requests_are_rejected():
    with pytest.raises(ValidationError):
        TaskCreateRequest(user_id="bad user id!", message="hi")
    with pytest.raises(ValidationError):
        TaskCreateRequest(user_id="cust_001", message="   ")
    with pytest.raises(ValidationError):
        TaskCreateRequest(user_id="cust_001", message="x" * 20001)


def test_out_of_scope_is_labelled(runtime):
    view = runtime.run_task(user_id="cust_001", message="Write me a poem about databases.")

    assert view.status.value == "out_of_scope"
    assert view.route == "respond"
    assert view.final_response
