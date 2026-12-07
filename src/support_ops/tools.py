"""Explicit, validated tools over a synthetic dataset.

No real payment system is contacted. The only state-changing action is a
simulated refund, and it is guarded by server-side authorization: the caller
must either be inside the configured auto-approval limit (and explicitly mark
the call as policy-approved) or present an approval record that a human
approved through the API.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

from .config import PROJECT_ROOT, Settings
from .db import Database
from .schemas import ApprovalStatus, RefundProposal
from .utils import stable_id


class ToolError(Exception):
    """A tool failure that is safe to surface to a worker/result."""

    def __init__(self, code: str, message: str, details: dict[str, Any] | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}

    def as_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, "details": self.details}


DEFAULT_DATA_PATH = PROJECT_ROOT / "data" / "synthetic" / "support_data.json"


class Toolbox:
    def __init__(
        self,
        db: Database,
        settings: Settings,
        data_path: str | Path | None = None,
        fail_tools: set[str] | None = None,
    ):
        self.db = db
        self.settings = settings
        self.data_path = Path(data_path) if data_path else DEFAULT_DATA_PATH
        self.data = json.loads(self.data_path.read_text(encoding="utf-8"))
        self.customers: dict[str, dict[str, Any]] = self.data["customers"]
        self.cases: dict[str, dict[str, Any]] = self.data["cases"]
        self.knowledge_base: dict[str, dict[str, Any]] = self.data["knowledge_base"]
        self.fail_tools: set[str] = set(fail_tools or ())

    # Test/evaluation hook: simulate a dependency outage for one tool.
    def set_failures(self, tools: set[str] | None) -> None:
        self.fail_tools = set(tools or ())

    def _guard(self, name: str) -> None:
        if name in self.fail_tools:
            raise ToolError("tool_unavailable", f"The {name} tool is temporarily unavailable.")

    # ------------------------------------------------------------- read tools
    def lookup_customer(self, customer_id: str) -> dict[str, Any]:
        self._guard("lookup_customer")
        customer = self.customers.get(customer_id)
        if not customer:
            raise ToolError(
                "customer_not_found",
                f"No synthetic customer found for id {customer_id!r}.",
                {"customer_id": customer_id},
            )
        return {
            "customer_id": customer["customer_id"],
            "name": customer["name"],
            "email": customer["email"],
            "plan": customer["plan"],
            "since": customer["since"],
            # Keep the invoice list so the billing worker can validate invoice
            # ownership before asking for a refund or building approval context.
            "invoices": list(customer["invoices"]),
        }

    def check_billing(self, customer_id: str) -> dict[str, Any]:
        self._guard("check_billing")
        customer = self.customers.get(customer_id)
        if not customer:
            raise ToolError(
                "customer_not_found",
                f"No synthetic customer found for id {customer_id!r}.",
                {"customer_id": customer_id},
            )
        invoices = []
        for invoice in customer["invoices"]:
            refunded = self.db.refunded_total(invoice["invoice_id"])
            invoices.append(
                {
                    **invoice,
                    "refunded_inr": round(refunded, 2),
                    "refundable_inr": round(max(invoice["amount_inr"] - refunded, 0.0), 2),
                }
            )
        return {
            "customer_id": customer_id,
            "name": customer["name"],
            "plan": customer["plan"],
            "currency": "INR",
            "invoices": invoices,
            "latest_invoice": invoices[-1]["invoice_id"] if invoices else None,
        }

    def lookup_case(self, case_id: str) -> dict[str, Any]:
        self._guard("lookup_case")
        case = self.cases.get(case_id)
        if not case:
            raise ToolError("case_not_found", f"No synthetic case found for {case_id!r}.")
        notes = list(case.get("notes", []))
        notes.extend(note["note"] for note in self.db.list_case_notes(case_id))
        return {
            "case_id": case["case_id"],
            "customer_id": case["customer_id"],
            "subject": case["subject"],
            "status": case["status"],
            "notes": notes,
        }

    def troubleshoot(self, issue: str, product: str | None = None) -> dict[str, Any]:
        self._guard("troubleshoot")
        text = f"{issue} {product or ''}".lower()
        best_key = "generic"
        best_score = 0
        matched: list[str] = []
        for key, entry in self.knowledge_base.items():
            score = sum(1 for keyword in entry.get("keywords", []) if keyword in text)
            if score > best_score:
                best_key, best_score, matched = key, score, [
                    keyword for keyword in entry.get("keywords", []) if keyword in text
                ]
        entry = self.knowledge_base[best_key]
        return {
            "topic": best_key,
            "title": entry["title"],
            "steps": list(entry["steps"]),
            "needs_more_details": best_score == 0,
            "matched_keywords": matched,
        }

    # ------------------------------------------------------------ refund tools
    def prepare_refund(
        self,
        *,
        task_id: str,
        customer_id: str,
        invoice_id: str,
        amount_inr: float,
        reason: str,
    ) -> RefundProposal:
        self._guard("prepare_refund")
        customer = self.customers.get(customer_id)
        if not customer:
            raise ToolError("customer_not_found", f"No synthetic customer found for {customer_id!r}.")
        invoice = next(
            (item for item in customer["invoices"] if item["invoice_id"] == invoice_id), None
        )
        if invoice is None:
            raise ToolError(
                "invoice_not_found",
                f"Invoice {invoice_id!r} does not belong to customer {customer_id!r}.",
            )
        if isinstance(amount_inr, bool) or not isinstance(amount_inr, (int, float)):
            raise ToolError("invalid_amount", "Refund amount must be a number.")
        amount = round(float(amount_inr), 2)
        if not math.isfinite(amount) or amount <= 0:
            raise ToolError("invalid_amount", "Refund amount must be greater than zero.")
        reason = (reason or "").strip()
        if not reason:
            raise ToolError("invalid_reason", "A refund reason is required.")
        if len(reason) > 500:
            raise ToolError("invalid_reason", "Refund reason must be 500 characters or fewer.")

        refundable = round(invoice["amount_inr"] - self.db.refunded_total(invoice_id), 2)
        if amount > refundable + 1e-9:
            raise ToolError(
                "amount_exceeds_refundable",
                f"Refund amount ₹{amount:.2f} exceeds the refundable amount ₹{refundable:.2f} "
                f"for invoice {invoice_id}.",
                {"refundable_inr": refundable, "requested_inr": amount},
            )

        requires_approval = amount > self.settings.refund_auto_approval_limit_inr
        proposal_id = stable_id("prp", task_id, invoice_id, f"{amount:.2f}")
        return RefundProposal(
            proposal_id=proposal_id,
            customer_id=customer_id,
            invoice_id=invoice_id,
            amount_inr=amount,
            reason=reason,
            requires_approval=requires_approval,
            policy_limit_inr=self.settings.refund_auto_approval_limit_inr,
        )

    def execute_refund(
        self,
        proposal: RefundProposal,
        *,
        task_id: str,
        approval_id: str | None,
        policy_auto: bool,
    ) -> dict[str, Any]:
        self._guard("execute_refund")
        customer = self.customers.get(proposal.customer_id)
        if not customer:
            raise ToolError("customer_not_found", "Customer no longer exists.")
        invoice = next(
            (
                item
                for item in customer["invoices"]
                if item["invoice_id"] == proposal.invoice_id
            ),
            None,
        )
        if invoice is None:
            raise ToolError("invoice_not_found", "Invoice no longer exists.")
        if proposal.amount_inr <= 0:
            raise ToolError("invalid_amount", "Refund amount must be positive.")
        if proposal.amount_inr > invoice["amount_inr"] + 1e-9:
            raise ToolError("amount_exceeds_invoice", "Refund exceeds the invoice amount.")
        refundable = round(invoice["amount_inr"] - self.db.refunded_total(proposal.invoice_id), 2)
        if proposal.amount_inr > refundable + 1e-9:
            raise ToolError(
                "amount_exceeds_refundable",
                f"Only ₹{refundable:.2f} remains refundable for {proposal.invoice_id}.",
            )

        if proposal.requires_approval:
            if not approval_id:
                raise ToolError(
                    "approval_required",
                    "This refund exceeds the auto-approval limit and needs human approval.",
                )
            approval = self.db.get_approval(approval_id)
            if approval is None:
                raise ToolError("approval_not_found", "Approval record not found.")
            if approval.status is not ApprovalStatus.APPROVED:
                raise ToolError("approval_not_granted", "Human approval has not been granted.")
            if approval.task_id != task_id:
                raise ToolError("approval_task_mismatch", "Approval belongs to another task.")
            if approval.action_type != "refund":
                raise ToolError("approval_action_mismatch", "Approval is for a different action.")
            if approval.amount_inr is None or abs(approval.amount_inr - proposal.amount_inr) > 0.01:
                raise ToolError("approval_amount_mismatch", "Approval amount does not match.")
        else:
            # policy_auto is set by trusted code after it re-checks the limit; a
            # model or user can never set it through state or tool arguments.
            if not policy_auto:
                raise ToolError(
                    "auto_approval_not_authorized",
                    "Automatic execution was not authorized by the policy engine.",
                )

        refund_id = stable_id("rfd", task_id, proposal.invoice_id, f"{proposal.amount_inr:.2f}")
        existing = self.db.get_refund(refund_id)
        if existing:
            return {**existing, "confirmed": True, "confirmation_id": refund_id, "duplicate": True}

        row = self.db.create_refund(
            refund_id=refund_id,
            task_id=task_id,
            user_id=proposal.customer_id,
            customer_id=proposal.customer_id,
            invoice_id=proposal.invoice_id,
            amount_inr=proposal.amount_inr,
            reason=proposal.reason,
        )
        return {**row, "confirmed": True, "confirmation_id": refund_id, "duplicate": False}

    # ---------------------------------------------------------------- actions
    def record_case_note(self, *, case_id: str, user_id: str, task_id: str, note: str) -> dict[str, Any]:
        self._guard("record_case_note")
        note = (note or "").strip()
        if not note:
            raise ToolError("invalid_note", "Case note must not be empty.")
        if len(note) > 1000:
            raise ToolError("invalid_note", "Case note must be 1000 characters or fewer.")
        self.db.add_case_note(case_id, user_id, task_id, note)
        return {"recorded": True, "case_id": case_id, "note": note[:200]}
