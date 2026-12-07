"""Evaluation dataset and runner tests."""

from __future__ import annotations

import json

from support_ops.evaluation.dataset import EvalTask, load_dataset
from support_ops.evaluation.runner import run_evaluation


def test_dataset_has_at_least_30_unique_tasks():
    tasks = load_dataset()
    assert len(tasks) >= 30
    assert len({task.id for task in tasks}) == len(tasks)


def test_dataset_covers_required_categories():
    tasks = load_dataset()
    categories = {task.category for task in tasks}
    required = {
        "technical",
        "billing",
        "clarification",
        "high_value_refund",
        "low_value_refund",
        "rejected",
        "ambiguous",
        "out_of_scope",
        "malicious",
        "memory",
        "tool_failure",
    }
    assert required <= categories


def test_approval_expectations_are_consistent():
    for task in load_dataset():
        assert isinstance(task, EvalTask)
        if task.expected_approval is True:
            assert task.expected_outcome in {"waiting_for_approval", "rejected"}
        if task.expected_approval is False:
            assert task.expected_outcome != "waiting_for_approval"
        if task.decision:
            assert task.expected_approval is True


def test_each_task_declares_an_expected_route_and_outcome():
    for task in load_dataset():
        assert task.expected_route in {
            "billing_worker",
            "technical_worker",
            "clarify",
            "respond",
        }
        assert task.expected_outcome in {
            "completed",
            "waiting_for_approval",
            "waiting_for_clarification",
            "rejected",
            "failed",
            "out_of_scope",
            "max_steps_exceeded",
        }


def test_runner_produces_measured_report(tmp_path):
    report = run_evaluation(
        provider_name="rulebased",
        limit=6,
        output_dir=tmp_path,
        run_queue_scenarios=True,
    )

    assert report["provider_used"] == "rulebased"
    assert report["is_llm_evaluation"] is False
    assert report["dataset"]["task_count"] == 6
    assert len(report["results"]) == 6
    assert report["metrics"]["routing_accuracy"] is not None
    assert report["queue_scenarios"]["available"] is True
    assert report["queue_scenarios"]["duplicate_key"]["passed"] is True
    assert report["queue_scenarios"]["retry_then_success"]["attempts"] == 3

    files = list(tmp_path.glob("evaluation_*.json"))
    assert files, "runner must write a JSON report"
    payload = json.loads(files[0].read_text())
    assert payload["run_id"] == report["run_id"]
    assert payload["dataset"]["sha256"]


def test_runner_labels_rulebased_as_non_llm(tmp_path):
    report = run_evaluation(
        provider_name="rulebased", limit=3, output_dir=tmp_path, run_queue_scenarios=False
    )
    markdown_files = list(tmp_path.glob("evaluation_rulebased_*.md"))
    assert markdown_files
    markdown = markdown_files[0].read_text()
    assert "not an LLM evaluation" in markdown
    assert "rulebased" in markdown
