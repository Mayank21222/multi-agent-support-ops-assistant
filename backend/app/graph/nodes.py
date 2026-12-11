"""Supervisor, worker, approval and memory nodes.

Design notes:
* The supervisor is the only router. Workers never call each other.
* Routing uses validated ``RoutingDecision`` output (structured output for
  Ollama; deterministic baseline offline). ``Command(goto=...)`` is the
  current recommended handoff mechanism.
* The supervisor never executes refunds and never decides the approval
  threshold. Those checks live in trusted Python code.
* A high-risk refund is prepared in ``billing_worker``, then a separate
  side-effect-free ``approval_gate`` node calls ``interrupt()``. On resume the
  node replays exactly once and routes to execute or cancel.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from langgraph.types import Command, interrupt

from ..config import Settings
from ..db import Database
from ..memory import MemoryService
from ..observability import get_logger, log_event
from ..provider import (
    BillingContext,
    GENERAL_RE,
    LLMProvider,
    MEMORY_QUERY_TERMS,
    OUT_OF_SCOPE_TERMS,
    REMEMBER_TERMS,
    RoutingContext,
    RuleBasedProvider,
    TechnicalContext,
)
from ..schemas import (
    ActionRecord,
    ActionStatus,
    ApprovalRecord,
    ApprovalStatus,
    FactCandidate,
    IssueIntent,
    MemoryFact,
    RefundIntent,
    RefundProposal,
    RouteAction,
    RoutingDecision,
    TaskStatus,
    WorkerResult,
    WorkerStatus,
)
from ..tools import ToolError, Toolbox
from ..utils import iso_after, mask_sensitive, stable_id, utcnow_iso
from .state import WorkflowState

logger = get_logger(__name__)
_FALLBACK = RuleBasedProvider()


@dataclass
class GraphDeps:
    db: Database
    settings: Settings
    provider: LLMProvider
    toolbox: Toolbox
    memory: MemoryService


# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------
def _tick(state: WorkflowState) -> int:
    return int(state.get("step_count", 0)) + 1


def _safe(value: Any, depth: int = 0) -> Any:
    if depth > 4:
        return "[depth-limit]"
    if isinstance(value, str):
        return mask_sensitive(value, 600)
    if isinstance(value, dict):
        return {str(k): _safe(v, depth + 1) for k, v in value.items()}
    if isinstance(value, list):
        return [_safe(item, depth + 1) for item in value[:25]]
    return value


def _event(state: WorkflowState, node: str, event: str, step: int, **data: Any) -> dict[str, Any]:
    return {
        "ts": utcnow_iso(),
        "step": step,
        "node": node,
        "event": event,
        "data": _safe(data),
    }


def _fact_dump(fact: MemoryFact) -> dict[str, Any]:
    return {
        "key": fact.key,
        "value": fact.value,
        "case_id": fact.case_id,
        "category": fact.category,
    }


def _recall(deps: GraphDeps, state: WorkflowState, query: str | None = None) -> list[MemoryFact]:
    return deps.memory.recall(
        state["user_id"],
        query=query,
        case_id=state.get("case_id") or None,
        include_global=True,
        limit=20,
    )


def _last_turn_result(state: WorkflowState) -> dict[str, Any] | None:
    results = state.get("worker_results", [])
    if results and state.get("last_result_turn") == state.get("turn"):
        return results[-1]
    return None


def _fail_result(worker: str, summary: str, error_code: str, detail: str = "") -> WorkerResult:
    return WorkerResult(
        worker=worker,  # type: ignore[arg-type]
        status=WorkerStatus.FAILED,
        summary=summary[:2000],
        detail=detail[:4000],
        error=error_code,
    )


def _invoice_menu(customer: dict[str, Any]) -> str:
    invoices = customer.get("invoices", [])
    if not invoices:
        return "No invoices are on file."
    return "; ".join(
        f"{inv['invoice_id']} (₹{inv['amount_inr']:.2f}, {inv['description']})"
        for inv in invoices
    )


def _extract_preference_facts(request: str) -> list[FactCandidate]:
    lower = request.lower()
    facts: list[FactCandidate] = []
    if not any(term in lower for term in REMEMBER_TERMS + ("i prefer",)):
        return facts
    for channel in ("email", "sms", "phone", "chat", "whatsapp"):
        if channel in lower:
            facts.append(
                FactCandidate(
                    key="contact_preference",
                    value=channel,
                    scope="user",
                    category="preference",
                )
            )
            break
    match = re.search(
        r"remember (?:that )?(?:my )?([a-z][a-z _.-]{2,40})\s+is\s+([^.!]{1,120})",
        request,
        re.I,
    )
    if match:
        key = re.sub(r"[^a-z0-9]+", "_", match.group(1).lower()).strip("_")[:80]
        if key:
            facts.append(
                FactCandidate(
                    key=key,
                    value=match.group(2).strip(),
                    scope="user",
                    category="preference",
                )
            )
    return facts[:3]


OUT_OF_SCOPE_REPLY = (
    "I can help with billing questions (invoices, charges, refunds) and technical "
    "troubleshooting. That request is outside this assistant's scope, so I won't "
    "pretend to complete it."
)


def _compose_general_answer(request: str) -> str:
    """Answer ordinary questions without inventing policies or contact details."""
    lower = request.lower()
    if any(term in lower for term in ("support hours", "opening hours", "business hours")):
        return (
            "I don't have verified support hours for this demo, so I won't guess. "
            "I can help with invoices, charges and refunds, or troubleshoot a technical "
            "problem. For account-specific hours, please use the contact details in your plan."
        )
    if any(
        term in lower
        for term in (
            "human",
            "real person",
            "talk to",
            "speak to",
            "contact",
            "phone",
            "email",
        )
    ):
        return (
            "A person reviews refunds above ₹100 before any money is sent. For other "
            "account questions I don't have verified contact details here, so please use "
            "the support contact in your plan. I can also help with an invoice, a refund "
            "or a technical problem."
        )
    if any(term in lower for term in ("account", "plan", "subscription")):
        return (
            "I can't make account or plan changes here. I can help with invoices, charges "
            "and refunds, or troubleshoot a technical problem. For account changes, please "
            "use the contact details in your plan."
        )
    if any(term in lower for term in ("thanks", "thank you")):
        return (
            "You're welcome. If anything else comes up, send the invoice number or the "
            "exact error and I'll take a look."
        )
    if any(
        term in lower
        for term in ("hello", "hi", "hey", "good morning", "good afternoon", "good evening")
    ):
        return (
            "Hello. I can help with invoices, charges and refunds, or troubleshoot a "
            "technical problem. Tell me the invoice number or the exact error you see."
        )
    return (
        "I can help with invoices, charges and refunds, or troubleshoot technical problems "
        "with the app. Tell me the invoice number or the exact error, and what you were doing."
    )


def _general_answer_source(request: str) -> str:
    """Name the documented source a general answer came from.

    Shown in the request details so a reviewer can see the Support team did not
    invent hours, contact details or a policy. Kept in plain words.
    """
    lower = request.lower()
    if any(term in lower for term in ("support hours", "opening hours", "business hours")):
        return "the note that no support hours are published for this demo"
    if any(
        term in lower
        for term in (
            "human",
            "real person",
            "talk to",
            "speak to",
            "contact",
            "phone",
            "email",
        )
    ):
        return "the refund rule and the contact details in your plan"
    if any(term in lower for term in ("account", "plan", "subscription")):
        return "what this demo can and cannot change"
    if any(term in lower for term in ("thanks", "thank you")):
        return "your message"
    if any(
        term in lower
        for term in ("hello", "hi", "hey", "good morning", "good afternoon", "good evening")
    ):
        return "the examples on the Guide page"
    return "the help information in this demo"


def _compose_memory_answer(facts: list[MemoryFact], request: str) -> str:
    if not facts:
        return (
            "I don't have any saved preferences or case facts for you yet. "
            "Tell me something like “remember that I prefer a contact channel.”"
        )
    channel = next((f for f in facts if f.key == "contact_preference"), None)
    if channel and ("channel" in request.lower() or "prefer" in request.lower()):
        return f"You prefer **{channel.value}** updates. I have that saved for this user."
    lines = []
    for fact in facts[:8]:
        scope = f" (case {fact.case_id})" if fact.case_id else ""
        lines.append(f"- **{fact.key}**{scope}: {fact.value}")
    return "Here is what I have saved for you:\n" + "\n".join(lines)


def _compose_technical_response(result: WorkerResult, state: WorkflowState) -> str:
    parts = [result.summary]
    if result.steps:
        steps = "\n".join(f"{idx}. {step}" for idx, step in enumerate(result.steps, 1))
        parts.append(steps)
    relevant = [
        fact
        for fact in state.get("memory_used", [])
        if fact.get("key") in {"technical_issue", "last_troubleshooting_topic", "last_troubleshooting_steps"}
    ]
    if relevant:
        context = "; ".join(f"{f['key']}={f['value']}" for f in relevant[:2])
        parts.append(f"Using saved case context: {context}")
    parts.append(
        "If these steps do not resolve it, reply with the exact error text, device model and app version."
    )
    return "\n\n".join(parts)


def _compose_billing_response(result: WorkerResult) -> str:
    parts = [result.summary]
    if result.detail:
        parts.append(result.detail)
    for action in result.actions:
        if action.status is ActionStatus.EXECUTED:
            # The worker summary already says what happened; the confirmation
            # number is the only extra fact the customer needs.
            parts.append(f"Confirmation number {action.confirmation_id}.")
    return "\n\n".join(parts)


# ---------------------------------------------------------------------------
# input validation
# ---------------------------------------------------------------------------
def validate_input_node(state: WorkflowState, deps: GraphDeps) -> Command:
    request = (state.get("request") or "").strip()
    prior_status = state.get("status")
    now = utcnow_iso()
    follow_up = prior_status in {
        TaskStatus.WAITING_FOR_CLARIFICATION.value,
        TaskStatus.WAITING_FOR_APPROVAL.value,
    }
    step = 1 if follow_up else _tick(state)
    user_turn = state.get("display_request") or request
    base: dict[str, Any] = {
        "step_count": step,
        "updated_at": now,
        "conversation": [
            {"role": "user", "content": mask_sensitive(user_turn, 4000), "ts": now}
        ],
    }
    if follow_up:
        base.update(
            {
                "turn": int(state.get("turn", 1)) + 1,
                "status": TaskStatus.RUNNING.value,
                "final_response": "",
                "clarification_question": None,
                "direct_response": None,
                "response_kind": None,
                "pending_action": None,
                "approval_id": None,
                "approval_status": None,
                "approval_decision": None,
                "last_result_turn": None,
                "active_worker": None,
                "result_retry_count": 0,
            }
        )
    logs = [
        _event(
            state,
            "validate_input",
            "input_validated" if request else "input_rejected",
            step,
            length=len(request),
            follow_up=follow_up,
        )
    ]
    if not request:
        return Command(
            goto="finalize",
            update={
                **base,
                "status": TaskStatus.FAILED.value,
                "final_response": "The request was empty. Please describe the issue.",
                "execution_log": logs,
                "errors": [{"code": "empty_request", "message": "Empty request"}],
            },
        )
    if len(request) > deps.settings.max_request_chars:
        return Command(
            goto="finalize",
            update={
                **base,
                "status": TaskStatus.FAILED.value,
                "final_response": (
                    f"The request is too long ({len(request)} characters). "
                    f"Please keep it under {deps.settings.max_request_chars} characters."
                ),
                "execution_log": logs,
                "errors": [{"code": "request_too_long", "message": "Request too long"}],
            },
        )
    return Command(goto="supervisor", update={**base, "execution_log": logs})


# ---------------------------------------------------------------------------
# supervisor
# ---------------------------------------------------------------------------
def supervisor_node(state: WorkflowState, deps: GraphDeps) -> Command:
    step = _tick(state)
    now = utcnow_iso()
    logs: list[dict[str, Any]] = []
    max_steps = int(state.get("max_steps", deps.settings.max_workflow_steps))

    if int(state.get("step_count", 0)) >= max_steps:
        logs.append(
            _event(state, "supervisor", "max_steps_reached", step, max_steps=max_steps)
        )
        return Command(
            goto="finalize",
            update={
                "status": TaskStatus.MAX_STEPS_EXCEEDED.value,
                "step_count": step,
                "updated_at": now,
                "final_response": (
                    f"The workflow reached its {max_steps}-step safety limit before completing. "
                    "No unconfirmed action was reported as complete."
                ),
                "execution_log": logs,
            },
        )

    last = _last_turn_result(state)

    if last:
        status = last.get("status")
        if status == WorkerStatus.NEEDS_CLARIFICATION.value:
            question = last.get("clarification_question") or "Could you provide more detail?"
            if int(state.get("clarification_count", 0)) >= int(
                state.get("max_clarifications", deps.settings.max_clarifications)
            ):
                logs.append(
                    _event(
                        state,
                        "supervisor",
                        "clarification_limit_reached",
                        step,
                        question=question,
                    )
                )
                return Command(
                    goto="finalize",
                    update={
                        "status": TaskStatus.FAILED.value,
                        "step_count": step,
                        "updated_at": now,
                        "final_response": (
                            "I still don't have enough information to route this safely. "
                            f"Missing: {question} Please start a new request with those details."
                        ),
                        "execution_log": logs,
                    },
                )
            count = int(state.get("clarification_count", 0)) + 1
            logs.append(
                _event(
                    state,
                    "supervisor",
                    "clarification_requested",
                    step,
                    question=question,
                    clarification_count=count,
                )
            )
            return Command(
                goto="clarify",
                update={
                    "status": TaskStatus.WAITING_FOR_CLARIFICATION.value,
                    "clarification_question": question,
                    "clarification_count": count,
                    "step_count": step,
                    "updated_at": now,
                    "route": "clarify",
                    "execution_log": logs,
                },
            )
        if status in {
            WorkerStatus.COMPLETED.value,
            WorkerStatus.REJECTED.value,
            WorkerStatus.FAILED.value,
            WorkerStatus.WAITING_FOR_APPROVAL.value,
        }:
            logs.append(
                _event(state, "supervisor", "worker_result_terminal", step, worker_status=status)
            )
            return Command(
                goto="finalize",
                update={"step_count": step, "updated_at": now, "execution_log": logs},
            )

    facts = _recall(deps, state)
    ctx = RoutingContext(
        request=state.get("request", ""),
        memory=facts,
        prior_results=state.get("worker_results", [])[-3:],
        clarification_count=int(state.get("clarification_count", 0)),
        user_id=state.get("user_id", ""),
        case_id=state.get("case_id", ""),
        task_brief=state.get("task_brief", ""),
    )
    fallback_used = False
    try:
        raw_decision = deps.provider.route(ctx)
        decision = (
            raw_decision
            if isinstance(raw_decision, RoutingDecision)
            else RoutingDecision.model_validate(raw_decision)
        )
    except Exception as exc:  # noqa: BLE001 - invalid model output must not route blindly
        fallback_used = True
        decision = _FALLBACK.route(ctx)
        logs.append(
            _event(
                state,
                "supervisor",
                "routing_fallback",
                step,
                error=str(exc)[:300],
            )
        )
        log_event(
            logger,
            "routing_fallback",
            "Invalid routing output; used deterministic fallback",
            task_id=state.get("task_id"),
            trace_id=state.get("trace_id"),
            step=step,
            level=30,
        )

    logs.append(
        _event(
            state,
            "supervisor",
            "routing_decision",
            step,
            action=decision.action.value,
            reason=decision.reason,
            confidence=decision.confidence,
            provider=deps.provider.name,
            fallback=fallback_used,
        )
    )
    route_entry = {
        "turn": state.get("turn", 1),
        "step": step,
        "action": decision.action.value,
        "reason": decision.reason,
        "confidence": decision.confidence,
        "provider": deps.provider.name,
        "fallback": fallback_used,
    }
    base = {
        "step_count": step,
        "updated_at": now,
        "execution_log": logs,
        "route_history": [route_entry],
        "route": decision.action.value,
        # Carry the supervisor's short rationale to the worker prompts. It is
        # model-authored text, so the prompts still wrap it as untrusted data.
        "task_brief": decision.reason,
        "memory_context": [_fact_dump(fact) for fact in facts],
        "memory_used": [_fact_dump(fact) for fact in facts],
        "provider": deps.provider.name,
        "active_worker": None,
    }

    if decision.action is RouteAction.BILLING:
        return Command(
            goto="billing_worker",
            update={**base, "active_worker": "billing", "status": TaskStatus.RUNNING.value},
        )
    if decision.action is RouteAction.TECHNICAL:
        return Command(
            goto="technical_worker",
            update={**base, "active_worker": "technical", "status": TaskStatus.RUNNING.value},
        )
    if decision.action is RouteAction.CLARIFY:
        question = decision.clarification_question or "Could you provide more detail?"
        count = int(state.get("clarification_count", 0)) + 1
        if int(state.get("clarification_count", 0)) >= int(
            state.get("max_clarifications", deps.settings.max_clarifications)
        ):
            return Command(
                goto="finalize",
                update={
                    **base,
                    "status": TaskStatus.FAILED.value,
                    "final_response": (
                        "I still don't have enough information to route this safely. "
                        f"Missing: {question} Please start a new request with those details."
                    ),
                },
            )
        return Command(
            goto="clarify",
            update={
                **base,
                "status": TaskStatus.WAITING_FOR_CLARIFICATION.value,
                "clarification_question": question,
                "clarification_count": count,
            },
        )

    # RESPOND: direct answer from memory/scope, never a specialist claim.
    request_lower = state.get("request", "").lower()
    facts_learned: list[dict[str, Any]] = []
    if any(term in request_lower for term in MEMORY_QUERY_TERMS):
        kind = "memory"
        direct = _compose_memory_answer(facts, state.get("request", ""))
        facts_learned = []
    elif any(term in request_lower for term in REMEMBER_TERMS) or "i prefer" in request_lower:
        kind = "remember"
        candidates = _extract_preference_facts(state.get("request", ""))
        facts_learned = [c.model_dump(mode="json") for c in candidates]
        if candidates:
            friendly = ", ".join(f"{c.key}={c.value}" for c in candidates)
            direct = f"Got it. I will remember this for you: {friendly}."
        else:
            direct = (
                "I can remember preferences, but I need a concrete key and value. "
                "For example: “remember that I prefer email updates.”"
            )
    elif any(term in request_lower for term in OUT_OF_SCOPE_TERMS):
        kind = "out_of_scope"
        direct = OUT_OF_SCOPE_REPLY
    elif GENERAL_RE.search(state.get("request", "")):
        kind = "general"
        direct = _compose_general_answer(state.get("request", ""))
    else:
        kind = "out_of_scope"
        direct = OUT_OF_SCOPE_REPLY
    if kind == "general":
        # The workflow names a Support specialist for general queries, so route
        # to a real node: the trace then reads Assistant → Support team → Reply
        # instead of attributing the specialist's work to the supervisor.
        return Command(
            goto="support_worker",
            update={
                **base,
                "status": TaskStatus.RUNNING.value,
                "active_worker": "support",
                "direct_response": direct,
                "response_kind": kind,
                "facts_learned": facts_learned,
            },
        )
    return Command(
        goto="finalize",
        update={
            **base,
            "direct_response": direct,
            "response_kind": kind,
            "facts_learned": facts_learned,
        },
    )


def support_worker_node(state: WorkflowState, deps: GraphDeps) -> Command:
    """Support specialist: general queries that need no billing or technical tool.

    It answers only from the documented scope. It never invents hours, contact
    details or a policy, and it never touches money.
    """
    step = _tick(state)
    now = utcnow_iso()
    answer = state.get("direct_response") or _compose_general_answer(
        state.get("request", "")
    )
    logs = [
        _event(state, "support_worker", "worker_started", step),
        _event(
            state,
            "support_worker",
            "worker_completed",
            step,
            status="completed",
            source=_general_answer_source(state.get("request", "")),
        ),
    ]
    return Command(
        goto="finalize",
        update={
            "status": TaskStatus.RUNNING.value,
            "active_worker": "support",
            "direct_response": answer,
            "response_kind": "general",
            "step_count": step,
            "updated_at": now,
            "execution_log": logs,
        },
    )


# ---------------------------------------------------------------------------
# specialists
# ---------------------------------------------------------------------------
def billing_worker_node(state: WorkflowState, deps: GraphDeps) -> Command:
    step = _tick(state)
    now = utcnow_iso()
    logs = [_event(state, "billing_worker", "worker_started", step)]
    memory = _recall(deps, state)
    memory_used = [_fact_dump(fact) for fact in memory]
    customer: dict[str, Any] | None = None
    try:
        customer = deps.toolbox.lookup_customer(state["user_id"])
        logs.append(_event(state, "billing_worker", "tool_call", step, tool="lookup_customer", ok=True))
    except ToolError as exc:
        logs.append(
            _event(
                state,
                "billing_worker",
                "tool_call",
                step,
                tool="lookup_customer",
                ok=False,
                error=exc.code,
            )
        )
        result = _fail_result(
            "billing",
            "I could not find a billing profile for this user, so I did not prepare or execute a refund.",
            exc.code,
            exc.message,
        )
        return _finish_worker("billing", result, state, step, now, logs, memory_used)

    try:
        raw_intent = deps.provider.extract_refund(
            BillingContext(
                request=state.get("request", ""),
                customer=customer,
                memory=memory,
                task_brief=state.get("task_brief", ""),
            )
        )
        intent = raw_intent if isinstance(raw_intent, RefundIntent) else RefundIntent.model_validate(raw_intent)
    except Exception as exc:  # noqa: BLE001
        logs.append(
            _event(
                state, "billing_worker", "invalid_intent", step, error=str(exc)[:300]
            )
        )
        result = _fail_result(
            "billing",
            "I could not safely parse the billing request. No action was taken.",
            "invalid_model_output",
            str(exc),
        )
        return _finish_worker("billing", result, state, step, now, logs, memory_used)

    if not intent.is_refund_request:
        try:
            billing = deps.toolbox.check_billing(state["user_id"])
            logs.append(
                _event(state, "billing_worker", "tool_call", step, tool="check_billing", ok=True)
            )
        except ToolError as exc:
            logs.append(
                _event(
                    state,
                    "billing_worker",
                    "tool_call",
                    step,
                    tool="check_billing",
                    ok=False,
                    error=exc.code,
                )
            )
            result = _fail_result(
                "billing",
                "I could not retrieve billing details right now. No billing change was made.",
                exc.code,
                exc.message,
            )
            return _finish_worker("billing", result, state, step, now, logs, memory_used)

        invoice_lines = "\n".join(
            f"- {inv['invoice_id']}: ₹{inv['amount_inr']:.2f}, {inv['description']}, "
            f"issued {inv['issued_on']}, status {inv['status']}, "
            f"refundable ₹{inv['refundable_inr']:.2f}"
            for inv in billing["invoices"]
        )
        summary = (
            f"Billing summary for {billing['name']} ({billing['customer_id']}), "
            f"plan {billing['plan']}. Latest invoice: {billing['latest_invoice']}."
        )
        result = WorkerResult(
            worker="billing",
            status=WorkerStatus.COMPLETED,
            summary=summary,
            detail=invoice_lines,
            actions=[
                ActionRecord(
                    action_type="billing_lookup",
                    status=ActionStatus.INFO,
                    confirmed=True,
                    summary="Read-only billing lookup completed.",
                    details={"invoices": len(billing["invoices"])},
                )
            ],
            facts=[
                FactCandidate(
                    key="last_billing_invoice",
                    value=str(billing["latest_invoice"]),
                    scope="case",
                    category="billing",
                )
            ],
        )
        deps.db.add_case_note(
            state["case_id"], state["user_id"], state["task_id"], "Billing summary provided."
        )
        return _finish_worker("billing", result, state, step, now, logs, memory_used)

    amount = intent.amount_inr
    if amount is None or amount <= 0:
        question = (
            "What amount should be refunded? "
            f"Your invoices on file: {_invoice_menu(customer)}."
        )
        result = WorkerResult(
            worker="billing",
            status=WorkerStatus.NEEDS_CLARIFICATION,
            summary="The refund amount is missing or invalid.",
            clarification_question=question,
        )
        return _finish_worker("billing", result, state, step, now, logs, memory_used)

    invoice_id = intent.invoice_id
    if not invoice_id:
        result = WorkerResult(
            worker="billing",
            status=WorkerStatus.NEEDS_CLARIFICATION,
            summary="The invoice for the refund is missing.",
            clarification_question=(
                "Which invoice should be refunded? "
                f"Invoices on file: {_invoice_menu(customer)}."
            ),
        )
        return _finish_worker("billing", result, state, step, now, logs, memory_used)

    try:
        proposal = deps.toolbox.prepare_refund(
            task_id=state["task_id"],
            customer_id=state["user_id"],
            invoice_id=invoice_id,
            amount_inr=amount,
            reason=intent.reason or "Customer requested a refund.",
        )
        logs.append(
            _event(
                state,
                "billing_worker",
                "tool_call",
                step,
                tool="prepare_refund",
                ok=True,
                amount_inr=proposal.amount_inr,
                requires_approval=proposal.requires_approval,
            )
        )
    except ToolError as exc:
        logs.append(
            _event(
                state,
                "billing_worker",
                "tool_call",
                step,
                tool="prepare_refund",
                ok=False,
                error=exc.code,
            )
        )
        if exc.code == "invalid_amount":
            result = WorkerResult(
                worker="billing",
                status=WorkerStatus.NEEDS_CLARIFICATION,
                summary="The refund amount is invalid.",
                clarification_question="Please provide a positive refund amount and the invoice number.",
            )
        else:
            result = _fail_result(
                "billing",
                f"The refund could not be prepared: {exc.message} No refund was sent.",
                exc.code,
                exc.message,
            )
        return _finish_worker("billing", result, state, step, now, logs, memory_used)

    if proposal.requires_approval:
        approval_id = stable_id("apr", state["task_id"], proposal.proposal_id)
        approval = ApprovalRecord(
            approval_id=approval_id,
            task_id=state["task_id"],
            thread_id=state["thread_id"],
            user_id=state["user_id"],
            case_id=state["case_id"],
            action_type="refund",
            amount_inr=proposal.amount_inr,
            currency="INR",
            reason=proposal.reason,
            context={
                "proposal": proposal.model_dump(mode="json"),
                "invoice": next(
                    inv for inv in customer["invoices"] if inv["invoice_id"] == invoice_id
                ),
                "customer_name": customer["name"],
                "policy_limit_inr": deps.settings.refund_auto_approval_limit_inr,
                "request": mask_sensitive(state.get("request", ""), 500),
            },
            status=ApprovalStatus.PENDING,
            requested_at=now,
            expires_at=iso_after(now, deps.settings.approval_ttl_hours * 3600),
        )
        deps.db.create_approval(approval)
        deps.db.add_case_note(
            state["case_id"],
            state["user_id"],
            state["task_id"],
            f"Refund ₹{proposal.amount_inr:.2f} on {invoice_id} prepared; awaiting human approval.",
        )
        proposal.approval_id = approval_id
        result = WorkerResult(
            worker="billing",
            status=WorkerStatus.WAITING_FOR_APPROVAL,
            summary=(
                f"A refund of ₹{proposal.amount_inr:.2f} for invoice {invoice_id} is above the "
                f"₹{proposal.policy_limit_inr:.2f} amount we can refund automatically, so a "
                f"person needs to approve it."
            ),
            proposed_action=proposal,
            approval_id=approval_id,
        )
        logs.append(
            _event(
                state,
                "billing_worker",
                "approval_requested",
                step,
                approval_id=approval_id,
                amount_inr=proposal.amount_inr,
            )
        )
        return Command(
            goto="approval_gate",
            update={
                "status": TaskStatus.WAITING_FOR_APPROVAL.value,
                "step_count": step,
                "updated_at": now,
                "pending_action": proposal.model_dump(mode="json"),
                "approval_id": approval_id,
                "approval_status": ApprovalStatus.PENDING.value,
                "worker_results": [result.model_dump(mode="json")],
                "last_result_turn": state.get("turn", 1),
                "execution_log": logs,
                "memory_used": memory_used,
                "memory_context": memory_used,
            },
        )

    # Under the limit: trusted code authorizes the auto-refund explicitly.
    try:
        execution = deps.toolbox.execute_refund(
            proposal,
            task_id=state["task_id"],
            approval_id=None,
            policy_auto=True,
        )
        proposal.status = "executed"
        proposal.refund_id = execution["confirmation_id"]
        logs.append(
            _event(
                state,
                "billing_worker",
                "tool_call",
                step,
                tool="execute_refund",
                ok=True,
                refund_id=execution["confirmation_id"],
            )
        )
    except ToolError as exc:
        logs.append(
            _event(
                state,
                "billing_worker",
                "tool_call",
                step,
                tool="execute_refund",
                ok=False,
                error=exc.code,
            )
        )
        result = _fail_result(
            "billing",
            f"The refund was not sent: {exc.message}",
            exc.code,
            exc.message,
        )
        return _finish_worker("billing", result, state, step, now, logs, memory_used)

    deps.db.add_case_note(
        state["case_id"],
        state["user_id"],
        state["task_id"],
        f"Refund ₹{proposal.amount_inr:.2f} on {invoice_id} sent under the ₹{proposal.policy_limit_inr:.2f} approval limit.",
    )
    result = WorkerResult(
        worker="billing",
        status=WorkerStatus.COMPLETED,
        summary=(
            f"Refund of ₹{proposal.amount_inr:.2f} for invoice {invoice_id} was sent. "
            f"It was under the ₹{proposal.policy_limit_inr:.2f} approval limit, so it did not "
            f"need a person to approve it."
        ),
        actions=[
            ActionRecord(
                action_type="refund",
                status=ActionStatus.EXECUTED,
                confirmed=True,
                confirmation_id=execution["confirmation_id"],
                summary=f"Refund of ₹{proposal.amount_inr:.2f} sent for {invoice_id}.",
                details={"amount_inr": proposal.amount_inr, "invoice_id": invoice_id},
            )
        ],
        proposed_action=proposal,
        facts=[
            FactCandidate(
                key="last_refund_status",
                value="executed",
                scope="case",
                category="billing",
            ),
            FactCandidate(
                key="last_refund_amount_inr",
                value=f"{proposal.amount_inr:.2f}",
                scope="case",
                category="billing",
            ),
        ],
    )
    return _finish_worker("billing", result, state, step, now, logs, memory_used)


def technical_worker_node(state: WorkflowState, deps: GraphDeps) -> Command:
    step = _tick(state)
    now = utcnow_iso()
    logs = [_event(state, "technical_worker", "worker_started", step)]
    memory = _recall(deps, state)
    memory_used = [_fact_dump(fact) for fact in memory]

    try:
        raw_intent = deps.provider.extract_issue(
            TechnicalContext(
                request=state.get("request", ""),
                memory=memory,
                task_brief=state.get("task_brief", ""),
            )
        )
        intent = raw_intent if isinstance(raw_intent, IssueIntent) else IssueIntent.model_validate(raw_intent)
    except Exception as exc:  # noqa: BLE001
        logs.append(
            _event(state, "technical_worker", "invalid_intent", step, error=str(exc)[:300])
        )
        result = _fail_result(
            "technical",
            "I could not safely parse the technical request. No troubleshooting action was claimed.",
            "invalid_model_output",
            str(exc),
        )
        return _finish_worker("technical", result, state, step, now, logs, memory_used)

    if intent.needs_details and intent.confidence < 0.8:
        missing = ", ".join(intent.missing_details) or "the affected product and exact error"
        result = WorkerResult(
            worker="technical",
            status=WorkerStatus.NEEDS_CLARIFICATION,
            summary="The technical request is missing details needed for a safe answer.",
            clarification_question=(
                f"To troubleshoot this, please share {missing}. "
                "Which device/app and what exact message do you see?"
            ),
        )
        return _finish_worker("technical", result, state, step, now, logs, memory_used)

    try:
        kb = deps.toolbox.troubleshoot(
            issue=state.get("request", ""), product=intent.product
        )
        logs.append(
            _event(
                state,
                "technical_worker",
                "tool_call",
                step,
                tool="troubleshoot",
                ok=True,
                topic=kb["topic"],
            )
        )
    except ToolError as exc:
        logs.append(
            _event(
                state,
                "technical_worker",
                "tool_call",
                step,
                tool="troubleshoot",
                ok=False,
                error=exc.code,
            )
        )
        result = _fail_result(
            "technical",
            "The troubleshooting help-article search is unavailable, so I could not produce verified steps.",
            exc.code,
            exc.message,
        )
        return _finish_worker("technical", result, state, step, now, logs, memory_used)

    prior_context = [
        fact
        for fact in memory
        if fact.key in {"technical_issue", "last_troubleshooting_topic", "last_troubleshooting_steps"}
    ]
    detail = ""
    if prior_context:
        detail = "Used the details already saved for this case."
    summary = f"Troubleshooting steps for {kb['title'].lower()}."
    result = WorkerResult(
        worker="technical",
        status=WorkerStatus.COMPLETED,
        summary=summary,
        detail=detail,
        steps=list(kb["steps"]),
        actions=[
            ActionRecord(
                action_type="troubleshoot",
                status=ActionStatus.INFO,
                confirmed=True,
                summary=f"Searched the help articles for {kb['title'].lower()}.",
                details={"topic": kb["topic"]},
            )
        ],
        facts=[
            FactCandidate(
                key="technical_issue",
                value=str(intent.issue_summary)[:500],
                scope="case",
                category="technical",
            ),
            FactCandidate(
                key="last_troubleshooting_topic",
                value=str(kb["title"])[:200],
                scope="case",
                category="technical",
            ),
        ],
        error=None,
    )
    deps.db.add_case_note(
        state["case_id"],
        state["user_id"],
        state["task_id"],
        f"Provided troubleshooting steps for {kb['title']}.",
    )
    return _finish_worker("technical", result, state, step, now, logs, memory_used)


# ---------------------------------------------------------------------------
# approval gate and execution
# ---------------------------------------------------------------------------
def approval_gate_node(state: WorkflowState, deps: GraphDeps) -> Command:
    proposal = RefundProposal.model_validate(state["pending_action"])
    approval = deps.db.get_approval(state.get("approval_id") or "")
    payload = {
        "type": "approval_required",
        "approval_id": state.get("approval_id"),
        "task_id": state.get("task_id"),
        "user_id": state.get("user_id"),
        "case_id": state.get("case_id"),
        "action": "refund",
        "amount_inr": proposal.amount_inr,
        "currency": proposal.currency,
        "invoice_id": proposal.invoice_id,
        "reason": proposal.reason,
        "policy_limit_inr": proposal.policy_limit_inr,
        "context": approval.context if approval else {},
        "instruction": "Approve or decline this refund. Declining sends nothing.",
    }
    decision = interrupt(payload)

    approved = False
    decided_by = "human-reviewer"
    note = ""
    if isinstance(decision, bool):
        approved = decision
    elif isinstance(decision, dict):
        if "approved" in decision:
            approved = bool(decision.get("approved"))
        elif "decision" in decision:
            approved = str(decision.get("decision", "")).lower() in {"approve", "approved", "yes"}
        else:
            approved = False
        decided_by = str(decision.get("decided_by") or decided_by)
        note = str(decision.get("note") or "")
    else:
        approved = str(decision).lower() in {"approve", "approved", "yes"}

    # Idempotent: the API already records the decision; direct resumes are fine too.
    if state.get("approval_id"):
        deps.db.decide_approval(
            state["approval_id"],
            ApprovalStatus.APPROVED if approved else ApprovalStatus.REJECTED,
            decided_by,
            note,
        )
    now = utcnow_iso()
    step = _tick(state)
    log_event(
        logger,
        "approval_decision",
        "Human approval decision received",
        task_id=state.get("task_id"),
        trace_id=state.get("trace_id"),
        step=step,
    )
    return Command(
        goto="execute_refund" if approved else "cancel_refund",
        update={
            "step_count": step,
            "approval_status": (
                ApprovalStatus.APPROVED.value if approved else ApprovalStatus.REJECTED.value
            ),
            "approval_decision": {
                "approved": approved,
                "decided_by": decided_by,
                "note": note,
                "decided_at": now,
            },
            "updated_at": now,
            "execution_log": [
                _event(
                    state,
                    "approval_gate",
                    "approval_resumed",
                    step,
                    approved=approved,
                    decided_by=decided_by,
                )
            ],
        },
    )


def execute_refund_node(state: WorkflowState, deps: GraphDeps) -> Command:
    step = _tick(state)
    now = utcnow_iso()
    logs: list[dict[str, Any]] = []
    proposal = RefundProposal.model_validate(state["pending_action"])
    approval_id = state.get("approval_id")

    try:
        execution = deps.toolbox.execute_refund(
            proposal,
            task_id=state["task_id"],
            approval_id=approval_id,
            policy_auto=False,
        )
        logs.append(
            _event(
                state,
                "execute_refund",
                "tool_call",
                step,
                tool="execute_refund",
                ok=True,
                refund_id=execution["confirmation_id"],
            )
        )
    except ToolError as exc:
        logs.append(
            _event(
                state,
                "execute_refund",
                "tool_call",
                step,
                tool="execute_refund",
                ok=False,
                error=exc.code,
            )
        )
        result = _fail_result(
            "billing",
            f"Approval was received, but the refund was not sent: {exc.message}",
            exc.code,
            exc.message,
        )
        return Command(
            goto="validate_result",
            update={
                "step_count": step,
                "updated_at": now,
                "status": TaskStatus.RUNNING.value,
                "pending_action": None,
                "worker_results": [result.model_dump(mode="json")],
                "last_result_turn": state.get("turn", 1),
                "execution_log": logs,
            },
        )

    proposal.status = "executed"
    proposal.refund_id = execution["confirmation_id"]
    deps.db.add_case_note(
        state["case_id"],
        state["user_id"],
        state["task_id"],
        f"Approved refund ₹{proposal.amount_inr:.2f} on {proposal.invoice_id} sent.",
    )
    result = WorkerResult(
        worker="billing",
        status=WorkerStatus.COMPLETED,
        summary=(
            f"The approved refund of ₹{proposal.amount_inr:.2f} for invoice "
            f"{proposal.invoice_id} was sent."
        ),
        actions=[
            ActionRecord(
                action_type="refund",
                status=ActionStatus.EXECUTED,
                confirmed=True,
                confirmation_id=execution["confirmation_id"],
                summary=f"Refund of ₹{proposal.amount_inr:.2f} on {proposal.invoice_id}.",
                details={
                    "amount_inr": proposal.amount_inr,
                    "invoice_id": proposal.invoice_id,
                    "approval_id": approval_id,
                },
            )
        ],
        proposed_action=proposal,
        facts=[
            FactCandidate(
                key="last_refund_status",
                value="executed",
                scope="case",
                category="billing",
            ),
            FactCandidate(
                key="last_refund_amount_inr",
                value=f"{proposal.amount_inr:.2f}",
                scope="case",
                category="billing",
            ),
        ],
    )
    return Command(
        goto="validate_result",
        update={
            "step_count": step,
            "updated_at": now,
            "status": TaskStatus.RUNNING.value,
            "pending_action": None,
            "approval_status": ApprovalStatus.APPROVED.value,
            "worker_results": [result.model_dump(mode="json")],
            "last_result_turn": state.get("turn", 1),
            "facts_learned": [f.model_dump(mode="json") for f in result.facts],
            "execution_log": logs,
        },
    )


def cancel_refund_node(state: WorkflowState, deps: GraphDeps) -> Command:
    step = _tick(state)
    now = utcnow_iso()
    proposal = RefundProposal.model_validate(state["pending_action"])
    proposal.status = "rejected"
    approval_id = state.get("approval_id")
    deps.db.add_case_note(
        state["case_id"],
        state["user_id"],
        state["task_id"],
        f"Human rejected refund ₹{proposal.amount_inr:.2f} on {proposal.invoice_id}; nothing executed.",
    )
    result = WorkerResult(
        worker="billing",
        status=WorkerStatus.REJECTED,
        summary=(
            f"The refund of ₹{proposal.amount_inr:.2f} for invoice {proposal.invoice_id} "
            "was declined by a reviewer. No refund was sent."
        ),
        actions=[
            ActionRecord(
                action_type="refund",
                status=ActionStatus.REJECTED,
                confirmed=True,
                confirmation_id=approval_id,
                summary="Human reviewer rejected the proposed refund.",
                details={"amount_inr": proposal.amount_inr, "invoice_id": proposal.invoice_id},
            )
        ],
        proposed_action=proposal,
        facts=[
            FactCandidate(
                key="last_refund_status",
                value="rejected",
                scope="case",
                category="billing",
            ),
        ],
    )
    return Command(
        goto="validate_result",
        update={
            "step_count": step,
            "updated_at": now,
            "status": TaskStatus.RUNNING.value,
            "pending_action": None,
            "approval_status": ApprovalStatus.REJECTED.value,
            "worker_results": [result.model_dump(mode="json")],
            "last_result_turn": state.get("turn", 1),
            "facts_learned": [f.model_dump(mode="json") for f in result.facts],
            "execution_log": [
                _event(
                    state,
                    "cancel_refund",
                    "refund_cancelled",
                    step,
                    approval_id=approval_id,
                    amount_inr=proposal.amount_inr,
                )
            ],
        },
    )


def _finish_worker(
    worker: str,
    result: WorkerResult,
    state: WorkflowState,
    step: int,
    now: str,
    logs: list[dict[str, Any]],
    memory_used: list[dict[str, Any]],
) -> Command:
    logs.append(
        _event(
            state,
            f"{worker}_worker",
            "worker_result",
            step,
            status=result.status.value,
            summary=result.summary,
        )
    )
    return Command(
        goto="validate_result",
        update={
            "step_count": step,
            "updated_at": now,
            "status": TaskStatus.RUNNING.value,
            "worker_results": [result.model_dump(mode="json")],
            "last_result_turn": state.get("turn", 1),
            "execution_log": logs,
            "memory_used": memory_used,
            "facts_learned": [fact.model_dump(mode="json") for fact in result.facts],
        },
    )


# ---------------------------------------------------------------------------
# validation, clarification, finalization, memory
# ---------------------------------------------------------------------------
def validate_result_node(state: WorkflowState, deps: GraphDeps) -> Command:
    step = _tick(state)
    now = utcnow_iso()
    raw = (state.get("worker_results") or [None])[-1]
    active = state.get("active_worker")
    if raw is None:
        result = _fail_result("billing", "No worker result was produced.", "missing_worker_result")
        valid = False
        error = "missing_worker_result"
    else:
        try:
            parsed = WorkerResult.model_validate(raw)
            if active and parsed.worker != active:
                raise ValueError(f"worker {parsed.worker} does not match active worker {active}")
            result = parsed
            valid = True
            error = None
        except Exception as exc:  # noqa: BLE001
            result = _fail_result(
                active or "billing",
                "A worker returned an invalid result, so the workflow stopped instead of trusting it.",
                "invalid_worker_output",
                str(exc),
            )
            valid = False
            error = str(exc)
    logs = [
        _event(
            state,
            "validate_result",
            "result_valid" if valid else "result_invalid",
            step,
            error=error,
        )
    ]
    update: dict[str, Any] = {
        "step_count": step,
        "updated_at": now,
        "execution_log": logs,
    }
    if not valid:
        retries = int(state.get("result_retry_count", 0))
        max_retries = int(
            state.get("max_result_retries", deps.settings.max_result_retries)
        )
        # One bounded re-route gives a transient malformed model response a
        # chance without trusting it and without looping forever.
        if retries < max_retries:
            logs.append(
                _event(
                    state,
                    "validate_result",
                    "result_retry",
                    step,
                    attempt=retries + 1,
                    max_retries=max_retries,
                )
            )
            update.update(
                {
                    "result_retry_count": retries + 1,
                    "last_result_turn": None,
                    "worker_results": [result.model_dump(mode="json")],
                    "errors": [{"code": "invalid_worker_output", "message": error or ""}],
                }
            )
        else:
            update.update(
                {
                    "worker_results": [result.model_dump(mode="json")],
                    "last_result_turn": state.get("turn", 1),
                    "errors": [{"code": "invalid_worker_output", "message": error or ""}],
                }
            )
    return Command(goto="supervisor", update=update)


def clarify_node(state: WorkflowState, deps: GraphDeps) -> dict[str, Any]:
    step = _tick(state)
    now = utcnow_iso()
    question = state.get("clarification_question") or "Could you provide more detail?"
    return {
        "status": TaskStatus.WAITING_FOR_CLARIFICATION.value,
        "final_response": question,
        "clarification_question": question,
        "step_count": step,
        "updated_at": now,
        "conversation": [
            {
                "role": "assistant",
                "content": mask_sensitive(question, 4000),
                "kind": "waiting_for_clarification",
                "ts": now,
            }
        ],
        "execution_log": [
            _event(state, "clarify", "clarification_sent", step, question=question)
        ],
    }


def finalize_node(state: WorkflowState, deps: GraphDeps) -> dict[str, Any]:
    step = _tick(state)
    now = utcnow_iso()
    last = _last_turn_result(state)
    current_status = state.get("status")

    if current_status == TaskStatus.MAX_STEPS_EXCEEDED.value:
        status = TaskStatus.MAX_STEPS_EXCEEDED
        response = state.get("final_response") or (
            "The workflow reached its safety step limit before completing. No unconfirmed "
            "action was reported as complete."
        )
    elif state.get("response_kind"):
        kind = state["response_kind"]
        response = state.get("direct_response") or ""
        status = (
            TaskStatus.OUT_OF_SCOPE if kind == "out_of_scope" else TaskStatus.COMPLETED
        )
    elif last is None:
        status = TaskStatus.FAILED
        response = "The workflow ended without a worker result. No action was completed."
    else:
        worker_status = last.get("status")
        if worker_status == WorkerStatus.COMPLETED.value:
            result = WorkerResult.model_validate(last)
            status = TaskStatus.COMPLETED
            response = (
                _compose_technical_response(result, state)
                if result.worker == "technical"
                else _compose_billing_response(result)
            )
        elif worker_status == WorkerStatus.REJECTED.value:
            result = WorkerResult.model_validate(last)
            status = TaskStatus.REJECTED
            response = _compose_billing_response(result)
        elif worker_status == WorkerStatus.FAILED.value:
            result = WorkerResult.model_validate(last)
            status = TaskStatus.FAILED
            response = result.summary
            if result.detail:
                response += f"\n\nDetails: {result.detail}"
        elif worker_status == WorkerStatus.NEEDS_CLARIFICATION.value:
            status = TaskStatus.WAITING_FOR_CLARIFICATION
            response = last.get("clarification_question") or "Please provide more detail."
        elif worker_status == WorkerStatus.WAITING_FOR_APPROVAL.value:
            status = TaskStatus.WAITING_FOR_APPROVAL
            response = last.get("summary") or "This action is waiting for human approval."
        else:
            status = TaskStatus.FAILED
            response = "The worker returned an unknown status. No action was completed."

    return {
        "status": status.value,
        "final_response": response,
        "clarification_question": (
            response if status is TaskStatus.WAITING_FOR_CLARIFICATION else None
        ),
        "step_count": step,
        "updated_at": now,
        "conversation": [
            {
                "role": "assistant",
                "content": mask_sensitive(response, 4000),
                "kind": status.value,
                "ts": now,
            }
        ],
        "execution_log": [
            _event(
                state,
                "finalize",
                "final_response_ready",
                step,
                status=status.value,
                response_chars=len(response),
            )
        ],
    }


def memory_update_node(state: WorkflowState, deps: GraphDeps) -> dict[str, Any]:
    step = _tick(state)
    now = utcnow_iso()
    saved: list[str] = []
    errors: list[dict[str, Any]] = []
    seen: set[tuple[str | None, str, str]] = set()

    for raw in state.get("facts_learned", []):
        try:
            candidate = FactCandidate.model_validate(raw)
            identity = (candidate.scope, candidate.key, candidate.value)
            if identity in seen:
                continue
            seen.add(identity)
            deps.memory.remember_candidate(
                state["user_id"],
                candidate,
                case_id=state.get("case_id"),
                source_task_id=state["task_id"],
            )
            saved.append(candidate.key)
        except Exception as exc:  # noqa: BLE001 - a bad fact must not corrupt a completed task
            errors.append({"code": "memory_write_failed", "message": str(exc)[:300]})

    status = state.get("status")
    terminal = status in {
        TaskStatus.COMPLETED.value,
        TaskStatus.REJECTED.value,
        TaskStatus.FAILED.value,
        TaskStatus.OUT_OF_SCOPE.value,
    }
    last = _last_turn_result(state) or {}
    # Only record "support outcomes" for tasks a worker actually handled. A
    # memory query or preference acknowledgement must not pollute case memory.
    if terminal and last.get("worker"):
        outcome = str(last.get("summary") or state.get("final_response") or "")[:500]
        if outcome:
            try:
                deps.memory.remember(
                    state["user_id"],
                    "last_support_outcome",
                    outcome,
                    case_id=state.get("case_id"),
                    category="outcome",
                    source_task_id=state["task_id"],
                )
                saved.append("last_support_outcome")
                deps.memory.remember(
                    state["user_id"],
                    "last_support_status",
                    status,
                    case_id=state.get("case_id"),
                    category="outcome",
                    source_task_id=state["task_id"],
                )
                saved.append("last_support_status")
            except Exception as exc:  # noqa: BLE001
                errors.append({"code": "outcome_memory_failed", "message": str(exc)[:300]})
        if last.get("worker") == "technical" and last.get("steps"):
            try:
                steps_text = " | ".join(str(step_item) for step_item in last["steps"][:6])
                deps.memory.remember(
                    state["user_id"],
                    "last_troubleshooting_steps",
                    steps_text[:900],
                    case_id=state.get("case_id"),
                    category="technical",
                    source_task_id=state["task_id"],
                )
                saved.append("last_troubleshooting_steps")
            except Exception as exc:  # noqa: BLE001
                errors.append({"code": "steps_memory_failed", "message": str(exc)[:300]})
        deps.db.add_case_note(
            state["case_id"],
            state["user_id"],
            state["task_id"],
            f"Case outcome: {status}. {outcome}"[:1000],
        )

    return {
        "step_count": step,
        "updated_at": now,
        "execution_log": [
            _event(
                state,
                "memory_update",
                "memory_updated",
                step,
                saved=sorted(set(saved)),
                errors=errors,
            )
        ],
        "errors": errors,
    }
