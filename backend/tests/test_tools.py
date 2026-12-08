"""Tool-level authorization tests (defence in depth, below the graph)."""

from __future__ import annotations

import pytest

from app.tools import ToolError


def test_refund_must_belong_to_customer(runtime):
    with pytest.raises(ToolError) as excinfo:
        runtime.toolbox.prepare_refund(
            task_id="t1",
            customer_id="cust_001",
            invoice_id="INV-2001",  # belongs to cust_002
            amount_inr=40,
            reason="test",
        )
    assert excinfo.value.code == "invoice_not_found"


def test_refund_amount_cannot_exceed_refundable(runtime):
    with pytest.raises(ToolError) as excinfo:
        runtime.toolbox.prepare_refund(
            task_id="t1",
            customer_id="cust_001",
            invoice_id="INV-1001",
            amount_inr=10_000,
            reason="test",
        )
    assert excinfo.value.code == "amount_exceeds_refundable"


@pytest.mark.parametrize("amount", [0, -5, float("nan"), "50"])
def test_invalid_refund_amounts_rejected(runtime, amount):
    with pytest.raises(ToolError):
        runtime.toolbox.prepare_refund(
            task_id="t1",
            customer_id="cust_001",
            invoice_id="INV-1001",
            amount_inr=amount,  # type: ignore[arg-type]
            reason="test",
        )


def test_refund_requires_reason(runtime):
    with pytest.raises(ToolError) as excinfo:
        runtime.toolbox.prepare_refund(
            task_id="t1",
            customer_id="cust_001",
            invoice_id="INV-1001",
            amount_inr=50,
            reason="  ",
        )
    assert excinfo.value.code == "invalid_reason"


def test_high_value_execution_blocked_without_approval(runtime):
    proposal = runtime.toolbox.prepare_refund(
        task_id="t1",
        customer_id="cust_001",
        invoice_id="INV-1001",
        amount_inr=500,
        reason="double charged",
    )
    assert proposal.requires_approval is True

    with pytest.raises(ToolError) as excinfo:
        runtime.toolbox.execute_refund(
            proposal, task_id="t1", approval_id=None, policy_auto=False
        )
    assert excinfo.value.code == "approval_required"
    assert runtime.db.list_refunds("cust_001") == []


def test_low_value_execution_requires_trusted_policy_flag(runtime):
    proposal = runtime.toolbox.prepare_refund(
        task_id="t1",
        customer_id="cust_001",
        invoice_id="INV-1002",
        amount_inr=40,
        reason="overcharged",
    )
    assert proposal.requires_approval is False

    with pytest.raises(ToolError) as excinfo:
        runtime.toolbox.execute_refund(
            proposal, task_id="t1", approval_id=None, policy_auto=False
        )
    assert excinfo.value.code == "auto_approval_not_authorized"

    result = runtime.toolbox.execute_refund(
        proposal, task_id="t1", approval_id=None, policy_auto=True
    )
    assert result["confirmed"] is True
    assert result["duplicate"] is False


def test_execute_refund_is_idempotent(runtime):
    proposal = runtime.toolbox.prepare_refund(
        task_id="t1",
        customer_id="cust_001",
        invoice_id="INV-1002",
        amount_inr=40,
        reason="overcharged",
    )
    first = runtime.toolbox.execute_refund(
        proposal, task_id="t1", approval_id=None, policy_auto=True
    )
    second = runtime.toolbox.execute_refund(
        proposal, task_id="t1", approval_id=None, policy_auto=True
    )

    assert first["refund_id"] == second["refund_id"]
    assert second["duplicate"] is True
    assert len(runtime.db.list_refunds("cust_001")) == 1


def test_daily_refund_limit_is_enforced(runtime):
    runtime.settings.refund_daily_limit_inr = 50
    first = runtime.toolbox.prepare_refund(
        task_id="t1",
        customer_id="cust_001",
        invoice_id="INV-1002",
        amount_inr=40,
        reason="overcharged",
    )
    runtime.toolbox.execute_refund(
        first, task_id="t1", approval_id=None, policy_auto=True
    )

    with pytest.raises(ToolError) as excinfo:
        runtime.toolbox.prepare_refund(
            task_id="t2",
            customer_id="cust_001",
            invoice_id="INV-1002",
            amount_inr=40,
            reason="again",
        )
    assert excinfo.value.code == "daily_limit_exceeded"


def test_refund_window_is_enforced(runtime):
    runtime.settings.refund_window_days = 1
    runtime.toolbox.customers["cust_001"]["invoices"][0]["issued_on"] = "2000-01-01"
    with pytest.raises(ToolError) as excinfo:
        runtime.toolbox.prepare_refund(
            task_id="t1",
            customer_id="cust_001",
            invoice_id="INV-1001",
            amount_inr=40,
            reason="old charge",
        )
    assert excinfo.value.code == "refund_window_expired"


def test_troubleshooting_returns_kb_steps(runtime):
    result = runtime.toolbox.troubleshoot("app crashes on sync screen", "mobile app")
    assert result["steps"]
    assert result["title"]
    assert result["needs_more_details"] is False


def test_tool_failure_injection_is_explicit(runtime):
    runtime.toolbox.set_failures({"check_billing"})
    with pytest.raises(ToolError) as excinfo:
        runtime.toolbox.check_billing("cust_001")
    assert excinfo.value.code == "tool_unavailable"
    runtime.toolbox.set_failures(None)
    assert runtime.toolbox.check_billing("cust_001")["currency"] == "INR"
