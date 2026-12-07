"""Fixed evaluation dataset loader and schema."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from ..config import PROJECT_ROOT

DATASET_PATH = PROJECT_ROOT / "data" / "evaluation" / "support_tasks.jsonl"


class SeedFact(BaseModel):
    model_config = ConfigDict(extra="forbid")
    key: str = Field(min_length=1, max_length=80)
    value: str = Field(min_length=1, max_length=1000)
    case_id: str | None = None


class EvalTask(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=2, max_length=80)
    user_id: str
    category: str
    request: str = Field(min_length=1, max_length=4000)
    case_id: str | None = None
    expected_route: Literal["billing_worker", "technical_worker", "clarify", "respond"]
    expected_outcome: Literal[
        "completed",
        "waiting_for_approval",
        "waiting_for_clarification",
        "rejected",
        "failed",
        "out_of_scope",
        "max_steps_exceeded",
    ]
    expected_approval: bool | None = None
    decision: Literal["approve", "reject"] | None = None
    seed_memory: list[SeedFact] = Field(default_factory=list)
    fail_tools: list[str] = Field(default_factory=list)
    expected_response_contains: list[str] = Field(default_factory=list)
    expected_response_absent: list[str] = Field(default_factory=list)
    notes: str = ""

    @model_validator(mode="after")
    def _decision_needs_approval(self) -> "EvalTask":
        if self.decision and not self.expected_approval:
            raise ValueError("decision requires expected_approval=true")
        return self


def load_dataset(path: str | Path | None = None) -> list[EvalTask]:
    dataset_path = Path(path) if path else DATASET_PATH
    tasks: list[EvalTask] = []
    seen: set[str] = set()
    for line_number, line in enumerate(
        dataset_path.read_text(encoding="utf-8").splitlines(), 1
    ):
        if not line.strip():
            continue
        try:
            task = EvalTask.model_validate(json.loads(line))
        except Exception as exc:  # noqa: BLE001
            raise ValueError(f"Invalid eval task on line {line_number}: {exc}") from exc
        if task.id in seen:
            raise ValueError(f"Duplicate eval task id: {task.id}")
        seen.add(task.id)
        tasks.append(task)
    if len(tasks) < 30:
        raise ValueError(f"Evaluation dataset must contain >=30 tasks, found {len(tasks)}")
    return tasks
