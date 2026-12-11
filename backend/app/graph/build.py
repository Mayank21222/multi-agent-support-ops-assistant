"""Compile the supervisor/worker graph.

Current LangGraph guidance: build the supervisor pattern directly instead of
using the archived ``langgraph-supervisor`` package. Handoffs are explicit
``Command(goto=...)`` transitions, and the supervisor is the only router.
"""

from __future__ import annotations

from functools import partial

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph

from .nodes import (
    GraphDeps,
    approval_gate_node,
    billing_worker_node,
    cancel_refund_node,
    clarify_node,
    execute_refund_node,
    finalize_node,
    memory_update_node,
    supervisor_node,
    support_worker_node,
    technical_worker_node,
    validate_input_node,
    validate_result_node,
)
from .state import WorkflowState


def build_graph(deps: GraphDeps, checkpointer: BaseCheckpointSaver | None = None):
    graph = StateGraph(WorkflowState)
    graph.add_node("validate_input", partial(validate_input_node, deps=deps))
    graph.add_node("supervisor", partial(supervisor_node, deps=deps))
    graph.add_node("billing_worker", partial(billing_worker_node, deps=deps))
    graph.add_node("technical_worker", partial(technical_worker_node, deps=deps))
    graph.add_node("support_worker", partial(support_worker_node, deps=deps))
    graph.add_node("validate_result", partial(validate_result_node, deps=deps))
    graph.add_node("approval_gate", partial(approval_gate_node, deps=deps))
    graph.add_node("execute_refund", partial(execute_refund_node, deps=deps))
    graph.add_node("cancel_refund", partial(cancel_refund_node, deps=deps))
    graph.add_node("clarify", partial(clarify_node, deps=deps))
    graph.add_node("finalize", partial(finalize_node, deps=deps))
    graph.add_node("memory_update", partial(memory_update_node, deps=deps))

    graph.add_edge(START, "validate_input")
    graph.add_edge("clarify", END)
    graph.add_edge("finalize", "memory_update")
    graph.add_edge("memory_update", END)

    # All other transitions are explicit Command(goto=...) handoffs from the
    # supervisor or the approval gate. Workers never route to each other.
    return graph.compile(checkpointer=checkpointer)
