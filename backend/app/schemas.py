"""Typed task, routing, tool, approval and queue schemas.

These models are the contract between the supervisor, workers, tools, API and
UI. Model-produced JSON is always validated with these schemas before it can
affect workflow state or simulated side effects.
"""

from __future__ import annotations

from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


def _normalize_confidence(value: Any) -> Any:
    """Accept models that return percentages (95) instead of 0..1 (0.95)."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return value
    if 1 < number <= 100:
        return number / 100.0
    return value


class RouteAction(str, Enum):
    BILLING = "billing_worker"
    TECHNICAL = "technical_worker"
    CLARIFY = "clarify"
    RESPOND = "respond"


class RoutingDecision(BaseModel):
    """Structured output of the supervisor.

    ``respond`` covers out-of-scope requests and direct answers that need no
    specialist (for example, "what do you remember about me?").
    """

    model_config = ConfigDict(extra="forbid")

    action: RouteAction
    reason: str = Field(min_length=1, max_length=500)
    confidence: float = Field(ge=0.0, le=1.0)
    task_brief: str = Field(default="", max_length=1000)
    clarification_question: str | None = Field(default=None, max_length=500)

    _confidence = field_validator("confidence", mode="before")(_normalize_confidence)

    @model_validator(mode="after")
    def _clarify_needs_question(self) -> "RoutingDecision":
        if self.action is RouteAction.CLARIFY and not (self.clarification_question or "").strip():
            raise ValueError("clarification_question is required when action=clarify")
        return self


class RefundIntent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    is_refund_request: bool = False
    amount_inr: float | None = Field(default=None, ge=0)
    invoice_id: str | None = None
    reason: str = Field(default="", max_length=500)
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)

    _confidence = field_validator("confidence", mode="before")(_normalize_confidence)


class IssueIntent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    issue_summary: str = Field(min_length=1, max_length=500)
    product: str | None = Field(default=None, max_length=100)
    needs_details: bool = False
    missing_details: list[str] = Field(default_factory=list, max_length=6)
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)

    _confidence = field_validator("confidence", mode="before")(_normalize_confidence)


class WorkerStatus(str, Enum):
    COMPLETED = "completed"
    NEEDS_CLARIFICATION = "needs_clarification"
    WAITING_FOR_APPROVAL = "waiting_for_approval"
    REJECTED = "rejected"
    FAILED = "failed"


class ActionStatus(str, Enum):
    PREPARED = "prepared"
    EXECUTED = "executed"
    REJECTED = "rejected"
    FAILED = "failed"
    INFO = "info"


class ActionRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action_type: str
    status: ActionStatus
    confirmed: bool = False
    summary: str = ""
    confirmation_id: str | None = None
    details: dict[str, Any] = Field(default_factory=dict)


class RefundProposal(BaseModel):
    model_config = ConfigDict(extra="forbid")

    proposal_id: str
    customer_id: str
    invoice_id: str
    amount_inr: float = Field(gt=0)
    currency: Literal["INR"] = "INR"
    reason: str = Field(min_length=1, max_length=500)
    requires_approval: bool
    policy_limit_inr: float = Field(ge=0)
    status: Literal["proposed", "executed", "rejected", "cancelled"] = "proposed"
    approval_id: str | None = None
    refund_id: str | None = None


class FactCandidate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: str = Field(min_length=1, max_length=80, pattern=r"^[a-zA-Z0-9_.-]+$")
    value: str = Field(min_length=1, max_length=1000)
    scope: Literal["user", "case"] = "case"
    category: str = Field(default="general", max_length=40)
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)


class WorkerResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    worker: Literal["billing", "technical"]
    status: WorkerStatus
    summary: str = Field(min_length=1, max_length=2000)
    detail: str = Field(default="", max_length=4000)
    actions: list[ActionRecord] = Field(default_factory=list)
    proposed_action: RefundProposal | None = None
    approval_id: str | None = None
    clarification_question: str | None = Field(default=None, max_length=500)
    steps: list[str] = Field(default_factory=list, max_length=12)
    facts: list[FactCandidate] = Field(default_factory=list, max_length=10)
    error: str | None = Field(default=None, max_length=500)

    @model_validator(mode="after")
    def _state_changing_actions_are_confirmed(self) -> "WorkerResult":
        for action in self.actions:
            if action.status is ActionStatus.EXECUTED and not action.confirmed:
                raise ValueError(f"executed action {action.action_type} must be confirmed")
            if action.status is ActionStatus.EXECUTED and not action.confirmation_id:
                raise ValueError(
                    f"executed action {action.action_type} must have a confirmation_id"
                )
        if self.status is WorkerStatus.WAITING_FOR_APPROVAL and not self.approval_id:
            raise ValueError("waiting_for_approval requires approval_id")
        if self.status is WorkerStatus.NEEDS_CLARIFICATION:
            if not (self.clarification_question or "").strip():
                raise ValueError("needs_clarification requires clarification_question")
        return self


class TaskStatus(str, Enum):
    RUNNING = "running"
    WAITING_FOR_APPROVAL = "waiting_for_approval"
    WAITING_FOR_CLARIFICATION = "waiting_for_clarification"
    COMPLETED = "completed"
    REJECTED = "rejected"
    FAILED = "failed"
    MAX_STEPS_EXCEEDED = "max_steps_exceeded"
    OUT_OF_SCOPE = "out_of_scope"


class ApprovalStatus(str, Enum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"


class ApprovalRecord(BaseModel):
    approval_id: str
    task_id: str
    thread_id: str
    user_id: str
    case_id: str
    action_type: str
    amount_inr: float | None = None
    currency: str = "INR"
    reason: str
    context: dict[str, Any] = Field(default_factory=dict)
    status: ApprovalStatus
    requested_at: str
    expires_at: str | None = None
    decided_at: str | None = None
    decided_by: str | None = None
    decision_note: str | None = None
    # Signed, short-lived payload that lets a fresh serverless instance rebuild
    # the paused workflow. Only present while the approval is pending.
    resume_token: str | None = None


class ApprovalDecisionRequest(BaseModel):
    decision: Literal["approve", "reject"]
    decided_by: str = Field(default="reviewer", min_length=1, max_length=80)
    note: str = Field(default="", max_length=1000)

    @field_validator("decided_by")
    @classmethod
    def _strip_decided_by(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("decided_by must not be blank")
        return value


class ApprovalReplayRequest(BaseModel):
    token: str = Field(min_length=20, max_length=20000)
    decision: Literal["approve", "reject"]
    decided_by: str = Field(default="reviewer", min_length=1, max_length=80)
    note: str = Field(default="", max_length=1000)

    @field_validator("decided_by")
    @classmethod
    def _strip_decided_by(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("decided_by must not be blank")
        return value


class TaskCreateRequest(BaseModel):
    user_id: str = Field(min_length=3, max_length=64, pattern=r"^[a-zA-Z0-9_.-]+$")
    message: str = Field(min_length=1, max_length=20000)
    case_id: str | None = Field(default=None, max_length=80, pattern=r"^[a-zA-Z0-9_.-]+$")
    thread_id: str | None = Field(default=None, max_length=80)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=200)

    @model_validator(mode="after")
    def _strip_message(self) -> "TaskCreateRequest":
        self.message = self.message.strip()
        if not self.message:
            raise ValueError("message must not be blank")
        return self


class TaskRecord(BaseModel):
    task_id: str
    thread_id: str
    trace_id: str
    user_id: str
    case_id: str
    # ``request`` is the full text used by the workflow. ``request_preview`` is
    # the masked value safe for list views and browser storage.
    request: str
    request_preview: str = ""
    status: TaskStatus
    route: str | None = None
    worker: str | None = None
    final_response: str = ""
    clarification_question: str | None = None
    pending_approval_id: str | None = None
    provider: str = "rulebased"
    step_count: int = 0
    max_steps: int = 8
    created_at: str
    updated_at: str


class TaskView(TaskRecord):
    worker_results: list[dict[str, Any]] = Field(default_factory=list)
    execution_log: list[dict[str, Any]] = Field(default_factory=list)
    approval: ApprovalRecord | None = None
    memory_used: list[dict[str, Any]] = Field(default_factory=list)
    # The user and assistant turns for this request, oldest first. A
    # clarification answer becomes its own user turn instead of overwriting
    # the original request on screen.
    conversation: list[dict[str, Any]] = Field(default_factory=list)


class JobAttempt(BaseModel):
    job_id: str
    attempt_number: int
    status: Literal["running", "succeeded", "failed"]
    error: str | None = None
    started_at: str
    finished_at: str | None = None


class JobRecord(BaseModel):
    job_id: str
    idempotency_key: str
    job_type: str
    payload: dict[str, Any]
    status: Literal["pending", "running", "succeeded", "failed", "dead_letter"]
    attempts: int
    max_attempts: int
    next_run_at: str
    lease_expires_at: str | None = None
    worker_id: str | None = None
    last_error: str | None = None
    result: dict[str, Any] | None = None
    created_at: str
    updated_at: str
    attempts_history: list[JobAttempt] = Field(default_factory=list)


class MemoryFact(BaseModel):
    fact_id: int
    user_id: str
    case_id: str | None = None
    key: str
    value: str
    category: str = "general"
    confidence: float = 1.0
    source_task_id: str | None = None
    expires_at: str | None = None
    created_at: str
    updated_at: str


class EvaluationRequest(BaseModel):
    provider: Literal["rulebased", "ollama", "gemini", "current"] = "current"
    limit: int | None = Field(default=None, ge=1, le=200)


class AccountPublic(BaseModel):
    """What the API may tell a caller about their own account."""

    user_id: str
    email: str
    display_name: str
    customer_id: str
    role: str = "admin"
    created_at: str | None = None
    last_login_at: str | None = None


class SessionResponse(BaseModel):
    account: AccountPublic
    token: str
    expires_at: int


class HealthResponse(BaseModel):
    status: str
    provider: str
    provider_healthy: bool
    database: bool
    checkpointer: str
    checkpointer_healthy: bool = True
    queue_backend: str
    queue_pending: int
    queue_running: int = 0
    queue_stale: int = 0
    memory_facts: int = 0
    # Serverless hosts wipe local storage between instances and cap request
    # duration; the console uses this to be explicit and to limit long runs.
    serverless: bool = False
    # True when an optional PostgreSQL ledger mirrors approvals/idempotency.
    shared_store: bool = False
    # "local", "shared" or "ephemeral": how long a saved request survives.
    persistence: str = "local"
    # Number of in-app accounts that exist on this deployment.
    accounts: int = 0
    # Providers that can actually run here, so the console never offers a
    # model it cannot reach (for example Ollama on a hosted deployment).
    eval_providers: list[str] = Field(default_factory=list)
    auth_mode: str = "demo"
    version: str = "0.1.0"
