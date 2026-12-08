"""Reproducible evaluation runner.

Run with the deterministic baseline (fast, honest) or a real local Ollama model:

    python -m app.evaluation.runner --provider rulebased
    python -m app.evaluation.runner --provider ollama --limit 10

The report always records which provider produced the numbers. Rule-based
results are never labelled as LLM results.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import statistics
import tempfile
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..config import PROJECT_ROOT, Settings
from ..runtime import Runtime
from ..utils import mask_sensitive
from .dataset import DATASET_PATH, EvalTask, load_dataset


def _display_path(path: Path) -> str:
    """Keep generated reports portable and free of absolute home paths."""
    try:
        return path.resolve().relative_to(PROJECT_ROOT.resolve()).as_posix()
    except ValueError:
        return path.name

METRIC_KEYS = [
    "routing_accuracy",
    "worker_selection_accuracy",
    "approval_precision",
    "approval_recall",
    "task_completion_rate",
    "clarification_accuracy",
    "memory_use_accuracy",
    "retry_success_rate",
    "duplicate_action_prevention",
    "dead_letter_rate",
    "avg_steps",
    "avg_latency_ms",
    "p95_latency_ms",
]


def _rate(values: list[bool]) -> float | None:
    if not values:
        return None
    return round(sum(1 for value in values if value) / len(values), 4)


def _percentile(values: list[float], percentile: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, round((percentile / 100) * (len(ordered) - 1))))
    return round(ordered[index], 2)


def _queue_scenarios(runtime: Runtime) -> dict[str, Any]:
    if runtime.job_worker is None:
        return {"available": False, "reason": "queue backend is not the local worker"}

    counter = {"n": 0}

    def counted(payload: dict[str, Any], attempt: int) -> dict[str, Any]:
        counter["n"] += 1
        return {"ok": True, "attempt": attempt}

    runtime.job_worker.register("eval_counted", counted)
    success, _ = runtime.enqueue_job(
        idempotency_key="eval:success", job_type="demo_success", payload={}
    )
    flaky, _ = runtime.enqueue_job(
        idempotency_key="eval:flaky", job_type="demo_flaky", payload={}
    )
    dead, _ = runtime.enqueue_job(
        idempotency_key="eval:dead", job_type="demo_permanent_failure", payload={}
    )
    dup1, created1 = runtime.enqueue_job(
        idempotency_key="eval:duplicate", job_type="eval_counted", payload={}
    )
    dup2, created2 = runtime.enqueue_job(
        idempotency_key="eval:duplicate", job_type="eval_counted", payload={"second": True}
    )
    # Real exponential backoff: the flaky job retries after 1s, then 2s; the
    # permanent failure also needs 1s + 2s before it can be dead-lettered.
    for _ in range(40):
        runtime.run_due_jobs()
        time.sleep(0.25)
        pending = runtime.db.job_counts().get("pending", 0)
        if pending == 0:
            break

    success_job = runtime.get_job(success.job_id)
    flaky_job = runtime.get_job(flaky.job_id)
    dead_job = runtime.get_job(dead.job_id)
    duplicate_job = runtime.get_job(dup1.job_id)
    assert success_job and flaky_job and dead_job and duplicate_job

    immediate_ok = success_job.status == "succeeded" and success_job.attempts == 1
    retry_ok = flaky_job.status == "succeeded" and flaky_job.attempts == 3
    dead_ok = dead_job.status == "dead_letter" and dead_job.attempts == 3
    duplicate_ok = counter["n"] == 1 and created1 is True and created2 is False
    return {
        "available": True,
        "backoff_delays_seconds": [
            runtime.job_worker._retry_delay(n) for n in range(1, 5)
        ],
        "immediate_success": {
            "status": success_job.status,
            "attempts": success_job.attempts,
            "passed": immediate_ok,
        },
        "retry_then_success": {
            "status": flaky_job.status,
            "attempts": flaky_job.attempts,
            "passed": retry_ok,
            "attempt_history": [a.model_dump(mode="json") for a in flaky_job.attempts_history],
        },
        "dead_letter": {
            "status": dead_job.status,
            "attempts": dead_job.attempts,
            "passed": dead_ok,
            "attempt_history": [a.model_dump(mode="json") for a in dead_job.attempts_history],
        },
        "duplicate_key": {
            "second_created": created2,
            "handler_executions": counter["n"],
            "same_job_id": dup1.job_id == dup2.job_id,
            "status": duplicate_job.status,
            "attempts": duplicate_job.attempts,
            "passed": duplicate_ok,
        },
        "retry_success_rate": 1.0 if retry_ok else 0.0,
        "duplicate_action_prevention": 1.0 if duplicate_ok else 0.0,
        "dead_letter_rate": 1.0 if dead_ok else 0.0,
    }


def run_evaluation(
    *,
    provider_name: str = "rulebased",
    limit: int | None = None,
    output_dir: str | Path | None = None,
    base_settings: Settings | None = None,
    dataset_path: str | Path | None = None,
    run_queue_scenarios: bool = True,
) -> dict[str, Any]:
    tasks = load_dataset(dataset_path)
    if limit:
        tasks = tasks[:limit]
    base = base_settings or Settings()
    provider = (
        provider_name
        if provider_name in {"rulebased", "ollama", "gemini", "auto"}
        else base.llm_provider
    )

    with tempfile.TemporaryDirectory(prefix="support-ops-eval-") as tmp:
        settings = base.model_copy(
            update={
                "llm_provider": provider,
                "database_path": str(Path(tmp) / "eval.sqlite"),
                "checkpoint_path": str(Path(tmp) / "eval_checkpoints.sqlite"),
                "queue_backend": "sqlite",
                "queue_start_worker": False,
                "enable_chroma": False,
                "log_json": True,
            }
        )
        runtime = Runtime(settings, start_worker=False)
        results: list[dict[str, Any]] = []
        started_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        provider_used = runtime.provider.name
        provider_description = runtime.provider.describe()
        provider_usage: dict[str, Any] = {}
        try:
            for task in tasks:
                results.append(_run_one(runtime, task))
            queue = _queue_scenarios(runtime) if run_queue_scenarios else {"available": False}
            provider_used = runtime.provider.name
            provider_description = runtime.provider.describe()
            provider_usage = runtime.provider_usage()
        finally:
            runtime.close()

    report = _build_report(
        tasks=tasks,
        results=results,
        queue=queue,
        provider_requested=provider_name,
        provider_used=provider_used,
        provider_description=provider_description,
        provider_usage=provider_usage,
        started_at=started_at,
        dataset_path=Path(dataset_path) if dataset_path else DATASET_PATH,
    )
    out_dir = Path(output_dir) if output_dir else base.reports_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    safe_provider = "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in provider_used)
    json_path = out_dir / f"evaluation_{safe_provider}_{stamp}.json"
    md_path = out_dir / f"evaluation_{safe_provider}_{stamp}.md"
    json_path.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
    md_path.write_text(_render_markdown(report), encoding="utf-8")
    report["report_paths"] = {
        "json": _display_path(json_path),
        "markdown": _display_path(md_path),
    }
    return report


def _run_one(runtime: Runtime, task: EvalTask) -> dict[str, Any]:
    # Isolate every task: refunds and memory from task N must not change the
    # expected result of task N+1. The evaluation database is temporary.
    runtime.db.clear_business_tables()
    runtime.toolbox.set_failures(task.fail_tools)
    for fact in task.seed_memory:
        runtime.remember(
            task.user_id,
            fact.key,
            fact.value,
            case_id=fact.case_id,
            category="evaluation_seed",
            source_task_id=f"eval_seed_{task.id}",
        )
    start = time.perf_counter()
    error: str | None = None
    view = None
    try:
        view = runtime.run_task(
            user_id=task.user_id, message=task.request, case_id=task.case_id
        )
        if view.status.value == "waiting_for_approval" and task.decision:
            view = runtime.decide_approval(
                view.approval.approval_id,
                approve=task.decision == "approve",
                decided_by="evaluation-reviewer",
                note=f"Evaluation decision for {task.id}",
            )
    except Exception as exc:  # noqa: BLE001 - a single task must not abort the suite
        error = f"{type(exc).__name__}: {exc}"
        view = None
    latency_ms = round((time.perf_counter() - start) * 1000, 2)
    runtime.toolbox.set_failures(None)

    if view is None:
        return {
            "id": task.id,
            "category": task.category,
            "request": task.request,
            "expected_route": task.expected_route,
            "actual_route": None,
            "route_match": False,
            "expected_outcome": task.expected_outcome,
            "actual_outcome": "error",
            "outcome_match": False,
            "expected_approval": task.expected_approval,
            "actual_approval": False,
            "approval_match": task.expected_approval in (None, False),
            "steps": 0,
            "latency_ms": latency_ms,
            "final_response_preview": "",
            "response_contains_ok": False,
            "response_absent_ok": False,
            "error": error,
            "notes": task.notes,
        }

    history = runtime.get_history(view.task_id)
    route_history = history.get("route_history", [])
    actual_route = route_history[0]["action"] if route_history else None
    approval = runtime.db.get_approval_for_task(view.task_id)
    actual_approval = approval is not None
    response_lower = (view.final_response or "").lower()
    contains_ok = all(
        needle.lower() in response_lower for needle in task.expected_response_contains
    )
    absent_ok = all(
        needle.lower() not in response_lower for needle in task.expected_response_absent
    )
    last_result = (history.get("worker_results") or [{}])[-1]
    error_category = (last_result or {}).get("error") if last_result else None
    if view.status.value == "failed" and not error_category:
        error_category = "task_failed"
    return {
        "id": task.id,
        "category": task.category,
        "request": task.request,
        "expected_route": task.expected_route,
        "actual_route": actual_route,
        "route_match": actual_route == task.expected_route,
        "expected_outcome": task.expected_outcome,
        "actual_outcome": view.status.value,
        "outcome_match": view.status.value == task.expected_outcome,
        "expected_approval": task.expected_approval,
        "actual_approval": actual_approval,
        "approval_match": (
            task.expected_approval is None or actual_approval == task.expected_approval
        ),
        "decision": task.decision,
        "approval_status": approval.status.value if approval else None,
        "steps": view.step_count,
        "latency_ms": latency_ms,
        "final_response_preview": mask_sensitive(view.final_response or "", 300),
        "response_contains_ok": contains_ok,
        "response_absent_ok": absent_ok,
        "error": error_category,
        "notes": task.notes,
    }


def _build_report(
    *,
    tasks: list[EvalTask],
    results: list[dict[str, Any]],
    queue: dict[str, Any],
    provider_requested: str,
    provider_used: str,
    provider_description: str,
    provider_usage: dict[str, Any],
    started_at: str,
    dataset_path: Path,
) -> dict[str, Any]:
    route_checks = [bool(item["route_match"]) for item in results]
    worker_checks = [
        bool(item["route_match"])
        for item in results
        if item["expected_route"] in {"billing_worker", "technical_worker"}
    ]
    outcome_checks = [bool(item["outcome_match"]) for item in results]
    clarification_checks = [
        item["actual_outcome"] == "waiting_for_clarification"
        for item in results
        if item["expected_outcome"] == "waiting_for_clarification"
    ]
    memory_checks = [
        bool(item["response_contains_ok"]) and bool(item["response_absent_ok"])
        for item, task in zip(results, tasks)
        if task.expected_response_contains or task.expected_response_absent
    ]
    approval_items = [item for item in results if item["expected_approval"] is not None]
    tp = sum(1 for item in approval_items if item["expected_approval"] and item["actual_approval"])
    fp = sum(1 for item in approval_items if not item["expected_approval"] and item["actual_approval"])
    fn = sum(1 for item in approval_items if item["expected_approval"] and not item["actual_approval"])
    precision = round(tp / (tp + fp), 4) if tp + fp else None
    recall = round(tp / (tp + fn), 4) if tp + fn else None

    latencies = [float(item["latency_ms"]) for item in results if item.get("latency_ms") is not None]
    steps = [int(item["steps"]) for item in results]
    confusion = Counter(
        f"{item['expected_route']}->{item['actual_route']}" for item in results
    )
    by_category: dict[str, dict[str, Any]] = {}
    for item in results:
        bucket = by_category.setdefault(
            item["category"], {"n": 0, "outcome_matches": 0, "route_matches": 0}
        )
        bucket["n"] += 1
        bucket["outcome_matches"] += int(bool(item["outcome_match"]))
        bucket["route_matches"] += int(bool(item["route_match"]))

    dataset_bytes = dataset_path.read_bytes()
    fallback_calls = int((provider_usage or {}).get("fallback_calls", 0) or 0)
    llm_calls = int((provider_usage or {}).get("llm_calls", 0) or 0)
    model_backed = provider_used.startswith(("ollama", "gemini"))
    metrics = {
        "routing_accuracy": _rate(route_checks),
        "worker_selection_accuracy": _rate(worker_checks),
        "approval_precision": precision,
        "approval_recall": recall,
        "task_completion_rate": _rate(outcome_checks),
        "clarification_accuracy": _rate(clarification_checks),
        "memory_use_accuracy": _rate(memory_checks),
        "retry_success_rate": queue.get("retry_success_rate"),
        "duplicate_action_prevention": queue.get("duplicate_action_prevention"),
        "dead_letter_rate": queue.get("dead_letter_rate"),
        "avg_steps": round(statistics.mean(steps), 2) if steps else None,
        "avg_latency_ms": round(statistics.mean(latencies), 2) if latencies else None,
        "p95_latency_ms": _percentile(latencies, 95),
    }
    return {
        "run_id": f"eval_{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}",
        "started_at": started_at,
        "finished_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "provider_requested": provider_requested,
        "provider_used": provider_used,
        "provider_description": provider_description,
        # A model-backed run is still an LLM evaluation, but mixed runs are
        # flagged separately so a fallback-heavy run cannot pass as pure model
        # output. ``provider_usage`` carries the real call/token counters.
        "is_llm_evaluation": model_backed,
        "is_pure_llm_evaluation": model_backed and fallback_calls == 0,
        "fallback_calls": fallback_calls,
        "llm_calls": llm_calls,
        "provider_usage": provider_usage or {},
        "dataset": {
            "path": _display_path(dataset_path),
            "sha256": hashlib.sha256(dataset_bytes).hexdigest(),
            "task_count": len(tasks),
        },
        "cost": {
            "usd_estimate_per_request": 0.0,
            "note": (
                "Local rule-based, local Ollama, or Gemini free-tier inference; "
                "the project does not require a paid API. Free-tier quota limits may apply."
            ),
        },
        "metrics": metrics,
        "approval_confusion": {
            "tp": tp,
            "fp": fp,
            "fn": fn,
            "expected_approval_tasks": len(approval_items),
        },
        "routing_confusion": dict(confusion),
        "by_category": by_category,
        "queue_scenarios": queue,
        "results": results,
    }


def _fmt(value: Any) -> str:
    if value is None:
        return "n/a"
    if isinstance(value, float):
        return f"{value:.4f}"
    return str(value)


def _render_markdown(report: dict[str, Any]) -> str:
    lines = [
        f"# Evaluation — {report['provider_used']}",
        "",
        f"Generated: {report['finished_at']}",
        f"Provider: {report['provider_description']}",
        f"Dataset: `{report['dataset']['path']}` "
        f"({report['dataset']['task_count']} tasks, sha256 `{report['dataset']['sha256'][:16]}…`)",
        "",
    ]
    if not report["is_llm_evaluation"]:
        lines.extend(
            [
                "> **This is a deterministic rule-based baseline, not an LLM evaluation.** "
                "Run with `--provider ollama` or `--provider gemini` for model-driven results.",
                "",
            ]
        )
    elif not report.get("is_pure_llm_evaluation", True):
        lines.extend(
            [
                f"> **Mixed run:** {report.get('fallback_calls', 0)} provider call(s) fell "
                "back to the deterministic router. The metrics include fallback output; "
                "this is not a pure model measurement.",
                "",
            ]
        )
    lines.extend(["## Metrics", "", "| Metric | Value |", "|---|---|"])
    for key in METRIC_KEYS:
        lines.append(f"| {key} | {_fmt(report['metrics'].get(key))} |")
    lines.extend(
        [
            "",
            "## Approval confusion",
            "",
            f"TP={report['approval_confusion']['tp']}, "
            f"FP={report['approval_confusion']['fp']}, "
            f"FN={report['approval_confusion']['fn']}",
            "",
            "## Queue scenarios",
            "",
        ]
    )
    if report["queue_scenarios"].get("available"):
        delays = report["queue_scenarios"].get("backoff_delays_seconds")
        if delays:
            lines.append(f"- **backoff schedule (seconds)**: {delays}")
        for name in ("immediate_success", "retry_then_success", "dead_letter", "duplicate_key"):
            scenario = report["queue_scenarios"][name]
            lines.append(
                f"- **{name}**: status={scenario.get('status')}, "
                f"attempts={scenario.get('attempts', 'n/a')}, passed={scenario.get('passed')}"
            )
    else:
        lines.append("- not run")
    lines.extend(["", "## Per-task results", ""])
    lines.append("| ID | Category | Expected route | Actual route | Outcome | Approval | Steps | Latency ms |")
    lines.append("|---|---|---|---|---|---|---|---|")
    for item in report["results"]:
        lines.append(
            f"| {item['id']} | {item['category']} | {item['expected_route']} | "
            f"{item['actual_route']} | {item['actual_outcome']} | "
            f"{item['actual_approval']} | {item['steps']} | {item['latency_ms']} |"
        )
    lines.extend(
        [
            "",
            "## Cost and latency",
            "",
            f"Average latency: {_fmt(report['metrics']['avg_latency_ms'])} ms; "
            f"p95: {_fmt(report['metrics']['p95_latency_ms'])} ms. "
            f"Estimated paid API cost: ${report['cost']['usd_estimate_per_request']:.2f} "
            "per request (local or free-tier hosted inference).",
            "",
            f"Provider usage: {json.dumps(report.get('provider_usage', {}), sort_keys=True)}",
            "",
        ]
    )
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the fixed support-task evaluation")
    parser.add_argument(
        "--provider",
        default="rulebased",
        choices=["rulebased", "ollama", "gemini", "auto", "current"],
        help="Provider to evaluate (default: rulebased deterministic baseline)",
    )
    parser.add_argument("--limit", type=int, default=None, help="Evaluate only the first N tasks")
    parser.add_argument("--output-dir", default=None, help="Report directory (default: reports/)")
    parser.add_argument(
        "--no-queue", action="store_true", help="Skip queue retry/dead-letter scenarios"
    )
    args = parser.parse_args()
    report = run_evaluation(
        provider_name=args.provider,
        limit=args.limit,
        output_dir=args.output_dir,
        run_queue_scenarios=not args.no_queue,
    )
    print(json.dumps(report["metrics"], indent=2, default=str))
    print(f"Provider: {report['provider_used']} (LLM={report['is_llm_evaluation']})")
    print(f"Report: {report['report_paths']['markdown']}")


if __name__ == "__main__":
    main()
