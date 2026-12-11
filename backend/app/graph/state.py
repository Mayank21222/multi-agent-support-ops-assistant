"""Explicit LangGraph state with reducers for audit-friendly lists.

The audit lists are append-only, but they are also part of every checkpoint and
API response. A capped reducer keeps the hot state bounded while the
``task_events`` table remains the complete audit trail.
"""

from __future__ import annotations

from typing import Annotated, Any, TypedDict


def _capped(limit: int):
    def append(left: list[Any] | None, right: list[Any] | None) -> list[Any]:
        merged = list(left or []) + list(right or [])
        return merged[-limit:] if len(merged) > limit else merged

    return append


_CONVERSATION = _capped(200)
_ROUTES = _capped(100)
_RESULTS = _capped(50)
_LOGS = _capped(500)
_ERRORS = _capped(50)
_FACTS = _capped(50)


class WorkflowState(TypedDict, total=False):
    # identity
    task_id: str
    thread_id: str
    trace_id: str
    user_id: str
    case_id: str

    # request / conversation
    request: str
    # The current turn as the customer typed it. ``request`` may carry the
    # original ask plus this answer for routing, but the transcript should only
    # show the answer once.
    display_request: str
    conversation: Annotated[list[dict[str, Any]], _CONVERSATION]

    # lifecycle
    status: str
    resolution: str | None
    step_count: int
    max_steps: int
    clarification_count: int
    max_clarifications: int
    result_retry_count: int
    max_result_retries: int
    turn: int
    last_result_turn: int | None
    started_at: str
    updated_at: str

    # outputs / approval
    final_response: str
    clarification_question: str | None
    direct_response: str | None
    response_kind: str | None
    pending_action: dict[str, Any] | None
    approval_id: str | None
    approval_status: str | None
    approval_decision: dict[str, Any] | None
    memory_context: list[dict[str, Any]]
    memory_used: list[dict[str, Any]]

    # routing / workers
    active_worker: str | None
    task_brief: str
    route: str | None
    route_history: Annotated[list[dict[str, Any]], _ROUTES]
    worker_results: Annotated[list[dict[str, Any]], _RESULTS]
    execution_log: Annotated[list[dict[str, Any]], _LOGS]
    errors: Annotated[list[dict[str, Any]], _ERRORS]
    facts_learned: Annotated[list[dict[str, Any]], _FACTS]

    # approvals
    pending_action: dict[str, Any] | None
    approval_id: str | None
    approval_status: str | None
    approval_decision: dict[str, Any] | None

    # memory / response
    memory_context: list[dict[str, Any]]
    memory_used: list[dict[str, Any]]
    direct_response: str | None
    response_kind: str | None
    clarification_question: str | None
    final_response: str
    provider: str


def initial_state(
    *,
    task_id: str,
    thread_id: str,
    trace_id: str,
    user_id: str,
    case_id: str,
    request: str,
    max_steps: int,
    max_clarifications: int,
    provider: str,
    started_at: str,
    max_result_retries: int = 1,
) -> WorkflowState:
    return WorkflowState(
        task_id=task_id,
        thread_id=thread_id,
        trace_id=trace_id,
        user_id=user_id,
        case_id=case_id,
        request=request,
        conversation=[],
        status="running",
        resolution=None,
        step_count=0,
        max_steps=max_steps,
        clarification_count=0,
        max_clarifications=max_clarifications,
        result_retry_count=0,
        max_result_retries=max_result_retries,
        turn=1,
        last_result_turn=None,
        started_at=started_at,
        updated_at=started_at,
        active_worker=None,
        task_brief="",
        route=None,
        route_history=[],
        worker_results=[],
        execution_log=[],
        errors=[],
        facts_learned=[],
        pending_action=None,
        approval_id=None,
        approval_status=None,
        approval_decision=None,
        memory_context=[],
        memory_used=[],
        direct_response=None,
        response_kind=None,
        clarification_question=None,
        final_response="",
        provider=provider,
    )
