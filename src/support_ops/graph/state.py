"""Explicit LangGraph state with reducers for audit-friendly lists."""

from __future__ import annotations

import operator
from typing import Annotated, Any, TypedDict


class WorkflowState(TypedDict, total=False):
    # identity
    task_id: str
    thread_id: str
    trace_id: str
    user_id: str
    case_id: str

    # request / conversation
    request: str
    conversation: Annotated[list[dict[str, Any]], operator.add]

    # lifecycle
    status: str
    resolution: str | None
    step_count: int
    max_steps: int
    clarification_count: int
    max_clarifications: int
    turn: int
    last_result_turn: int | None
    started_at: str
    updated_at: str

    # routing / workers
    active_worker: str | None
    route: str | None
    route_history: Annotated[list[dict[str, Any]], operator.add]
    worker_results: Annotated[list[dict[str, Any]], operator.add]
    execution_log: Annotated[list[dict[str, Any]], operator.add]
    errors: Annotated[list[dict[str, Any]], operator.add]
    facts_learned: Annotated[list[dict[str, Any]], operator.add]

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
        turn=1,
        last_result_turn=None,
        started_at=started_at,
        updated_at=started_at,
        active_worker=None,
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
