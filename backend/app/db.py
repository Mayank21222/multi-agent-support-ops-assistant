"""SQLite persistence for tasks, events, memory, approvals, refunds and jobs.

The LangGraph checkpointer has its own SQLite file. This database stores the
business record. Both are local-first; PostgreSQL/Redis are optional production
adapters documented in the README.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from .schemas import (
    ApprovalRecord,
    ApprovalStatus,
    JobAttempt,
    JobRecord,
    MemoryFact,
    TaskRecord,
    TaskStatus,
)
from .utils import iso_after, utcnow_iso

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    task_id TEXT PRIMARY KEY,
    thread_id TEXT NOT NULL,
    trace_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    case_id TEXT NOT NULL,
    request TEXT NOT NULL,
    status TEXT NOT NULL,
    route TEXT,
    worker TEXT,
    final_response TEXT NOT NULL DEFAULT '',
    clarification_question TEXT,
    pending_approval_id TEXT,
    provider TEXT NOT NULL DEFAULT 'rulebased',
    step_count INTEGER NOT NULL DEFAULT 0,
    max_steps INTEGER NOT NULL DEFAULT 8,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tasks_user ON tasks(user_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status);

CREATE TABLE IF NOT EXISTS task_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL,
    trace_id TEXT NOT NULL,
    event TEXT NOT NULL,
    payload TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_task ON task_events(task_id, id);

CREATE TABLE IF NOT EXISTS memory_facts (
    fact_id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id TEXT NOT NULL,
    scope TEXT NOT NULL DEFAULT '',
    key TEXT NOT NULL,
    value TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT 'general',
    source_task_id TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(user_id, scope, key)
);
CREATE INDEX IF NOT EXISTS idx_memory_user ON memory_facts(user_id, scope);

CREATE TABLE IF NOT EXISTS approvals (
    approval_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    thread_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    case_id TEXT NOT NULL,
    action_type TEXT NOT NULL,
    amount_inr REAL,
    currency TEXT NOT NULL DEFAULT 'INR',
    reason TEXT NOT NULL,
    context TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL,
    requested_at TEXT NOT NULL,
    decided_at TEXT,
    decided_by TEXT,
    decision_note TEXT
);
CREATE INDEX IF NOT EXISTS idx_approvals_status ON approvals(status, requested_at);

CREATE TABLE IF NOT EXISTS refunds (
    refund_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    customer_id TEXT NOT NULL,
    invoice_id TEXT NOT NULL,
    amount_inr REAL NOT NULL,
    currency TEXT NOT NULL DEFAULT 'INR',
    reason TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'executed',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_refunds_invoice ON refunds(invoice_id);
CREATE INDEX IF NOT EXISTS idx_refunds_user ON refunds(user_id);

CREATE TABLE IF NOT EXISTS case_notes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    case_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    note TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_notes_case ON case_notes(case_id, id);

CREATE TABLE IF NOT EXISTS jobs (
    job_id TEXT PRIMARY KEY,
    idempotency_key TEXT NOT NULL UNIQUE,
    job_type TEXT NOT NULL,
    payload TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 3,
    next_run_at TEXT NOT NULL,
    last_error TEXT,
    result TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_jobs_due ON jobs(status, next_run_at);

CREATE TABLE IF NOT EXISTS job_attempts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL,
    attempt_number INTEGER NOT NULL,
    status TEXT NOT NULL,
    error TEXT,
    started_at TEXT NOT NULL,
    finished_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_attempts_job ON job_attempts(job_id, attempt_number);
"""


class Database:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._write_lock = threading.RLock()
        self.initialize()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.path, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def initialize(self) -> None:
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(SCHEMA)

    # ------------------------------------------------------------------ tasks
    def upsert_task(self, **fields: Any) -> TaskRecord:
        now = utcnow_iso()
        task_id = fields["task_id"]
        existing = self.get_task_row(task_id)
        if existing:
            allowed = {
                "thread_id",
                "trace_id",
                "user_id",
                "case_id",
                "request",
                "status",
                "route",
                "worker",
                "final_response",
                "clarification_question",
                "pending_approval_id",
                "provider",
                "step_count",
                "max_steps",
            }
            # Nullable lifecycle fields must be updatable back to NULL: a task
            # that resumes from a clarification (or finishes after an approval)
            # clears them in state, and a stale value in SQLite would leak into
            # the task list. Other fields keep the "omit means unchanged" rule.
            clearable = {"route", "worker", "clarification_question", "pending_approval_id"}
            updates = {
                k: v
                for k, v in fields.items()
                if k in allowed and (v is not None or k in clearable)
            }
            if updates:
                assignments = ", ".join(f"{k}=?" for k in updates)
                values = list(updates.values())
                values.append(now)
                values.append(task_id)
                with self._connect() as conn:
                    conn.execute(
                        f"UPDATE tasks SET {assignments}, updated_at=? WHERE task_id=?", values
                    )
        else:
            record = {
                "task_id": task_id,
                "thread_id": fields.get("thread_id", task_id),
                "trace_id": fields.get("trace_id", ""),
                "user_id": fields["user_id"],
                "case_id": fields.get("case_id", task_id),
                "request": fields["request"],
                "status": fields.get("status", TaskStatus.RUNNING.value),
                "route": fields.get("route"),
                "worker": fields.get("worker"),
                "final_response": fields.get("final_response", ""),
                "clarification_question": fields.get("clarification_question"),
                "pending_approval_id": fields.get("pending_approval_id"),
                "provider": fields.get("provider", "rulebased"),
                "step_count": fields.get("step_count", 0),
                "max_steps": fields.get("max_steps", 8),
                "created_at": fields.get("created_at", now),
                "updated_at": now,
            }
            columns = ", ".join(record)
            placeholders = ", ".join("?" for _ in record)
            with self._connect() as conn:
                conn.execute(
                    f"INSERT INTO tasks ({columns}) VALUES ({placeholders})",
                    list(record.values()),
                )
        row = self.get_task_row(task_id)
        assert row is not None
        return _task_from_row(row)

    def get_task_row(self, task_id: str) -> sqlite3.Row | None:
        with self._connect() as conn:
            return conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()

    def get_task(self, task_id: str) -> TaskRecord | None:
        row = self.get_task_row(task_id)
        return _task_from_row(row) if row else None

    def find_task_by_thread(self, thread_id: str) -> TaskRecord | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM tasks WHERE thread_id=? ORDER BY created_at DESC LIMIT 1",
                (thread_id,),
            ).fetchone()
        return _task_from_row(row) if row else None

    def list_tasks(self, limit: int = 50, user_id: str | None = None) -> list[TaskRecord]:
        with self._connect() as conn:
            if user_id:
                rows = conn.execute(
                    "SELECT * FROM tasks WHERE user_id=? ORDER BY created_at DESC LIMIT ?",
                    (user_id, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM tasks ORDER BY created_at DESC LIMIT ?", (limit,)
                ).fetchall()
        return [_task_from_row(row) for row in rows]

    # ----------------------------------------------------------------- events
    def add_event(
        self, task_id: str, trace_id: str, event: str, payload: dict[str, Any] | None = None
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO task_events (task_id, trace_id, event, payload, created_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (task_id, trace_id, event, json.dumps(payload or {}, default=str), utcnow_iso()),
            )

    def list_events(self, task_id: str, limit: int = 500) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM task_events WHERE task_id=? ORDER BY id ASC LIMIT ?",
                (task_id, limit),
            ).fetchall()
        return [
            {
                "id": row["id"],
                "event": row["event"],
                "payload": _json_load(row["payload"]),
                "created_at": row["created_at"],
            }
            for row in rows
        ]

    # ----------------------------------------------------------------- memory
    def remember(
        self,
        user_id: str,
        key: str,
        value: str,
        *,
        case_id: str | None = None,
        category: str = "general",
        source_task_id: str | None = None,
    ) -> MemoryFact:
        scope = case_id or ""
        now = utcnow_iso()
        with self._write_lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO memory_facts
                    (user_id, scope, key, value, category, source_task_id, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id, scope, key) DO UPDATE SET
                    value=excluded.value,
                    category=excluded.category,
                    source_task_id=excluded.source_task_id,
                    updated_at=excluded.updated_at
                """,
                (user_id, scope, key, value, category, source_task_id, now, now),
            )
            row = conn.execute(
                "SELECT * FROM memory_facts WHERE user_id=? AND scope=? AND key=?",
                (user_id, scope, key),
            ).fetchone()
        assert row is not None
        return _memory_from_row(row)

    def recall(
        self,
        user_id: str,
        *,
        query: str | None = None,
        case_id: str | None = None,
        include_global: bool = True,
        all_scopes: bool = False,
        limit: int = 50,
    ) -> list[MemoryFact]:
        clauses = ["user_id=?"]
        params: list[Any] = [user_id]
        if not all_scopes:
            if case_id:
                if include_global:
                    clauses.append("scope IN (?, '')")
                    params.extend([case_id])
                else:
                    clauses.append("scope=?")
                    params.append(case_id)
            else:
                clauses.append("scope=''")
        if query:
            clauses.append("(lower(key) LIKE ? OR lower(value) LIKE ? OR lower(category) LIKE ?)")
            needle = f"%{query.lower()}%"
            params.extend([needle, needle, needle])
        params.append(limit)
        sql = (
            "SELECT * FROM memory_facts WHERE "
            + " AND ".join(clauses)
            + " ORDER BY updated_at DESC LIMIT ?"
        )
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [_memory_from_row(row) for row in rows]

    def update_memory(
        self,
        user_id: str,
        key: str,
        value: str,
        *,
        case_id: str | None = None,
        category: str | None = None,
    ) -> MemoryFact | None:
        scope = case_id or ""
        assignments = ["value=?", "updated_at=?"]
        params: list[Any] = [value, utcnow_iso()]
        if category is not None:
            assignments.append("category=?")
            params.append(category)
        params.extend([user_id, scope, key])
        with self._write_lock, self._connect() as conn:
            cur = conn.execute(
                f"UPDATE memory_facts SET {', '.join(assignments)}"
                " WHERE user_id=? AND scope=? AND key=?",
                params,
            )
            if cur.rowcount == 0:
                return None
            row = conn.execute(
                "SELECT * FROM memory_facts WHERE user_id=? AND scope=? AND key=?",
                (user_id, scope, key),
            ).fetchone()
        return _memory_from_row(row) if row else None

    def delete_memory_fact(self, user_id: str, key: str, case_id: str | None = None) -> bool:
        scope = case_id or ""
        with self._write_lock, self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM memory_facts WHERE user_id=? AND scope=? AND key=?",
                (user_id, scope, key),
            )
            return cur.rowcount > 0

    def clear_memory(self, user_id: str, case_id: str | None = None) -> int:
        with self._write_lock, self._connect() as conn:
            if case_id is None:
                cur = conn.execute("DELETE FROM memory_facts WHERE user_id=?", (user_id,))
            else:
                cur = conn.execute(
                    "DELETE FROM memory_facts WHERE user_id=? AND scope=?", (user_id, case_id)
                )
            return cur.rowcount

    # --------------------------------------------------------------- approvals
    def create_approval(self, approval: ApprovalRecord) -> ApprovalRecord:
        with self._write_lock, self._connect() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO approvals
                    (approval_id, task_id, thread_id, user_id, case_id, action_type,
                     amount_inr, currency, reason, context, status, requested_at,
                     decided_at, decided_by, decision_note)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    approval.approval_id,
                    approval.task_id,
                    approval.thread_id,
                    approval.user_id,
                    approval.case_id,
                    approval.action_type,
                    approval.amount_inr,
                    approval.currency,
                    approval.reason,
                    json.dumps(approval.context, default=str),
                    approval.status.value,
                    approval.requested_at,
                    approval.decided_at,
                    approval.decided_by,
                    approval.decision_note,
                ),
            )
        result = self.get_approval(approval.approval_id)
        assert result is not None
        return result

    def get_approval(self, approval_id: str) -> ApprovalRecord | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM approvals WHERE approval_id=?", (approval_id,)
            ).fetchone()
        return _approval_from_row(row) if row else None

    def get_approval_for_task(self, task_id: str) -> ApprovalRecord | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM approvals WHERE task_id=? ORDER BY requested_at DESC LIMIT 1",
                (task_id,),
            ).fetchone()
        return _approval_from_row(row) if row else None

    def list_approvals(
        self, status: ApprovalStatus | None = None, limit: int = 100
    ) -> list[ApprovalRecord]:
        with self._connect() as conn:
            if status:
                rows = conn.execute(
                    "SELECT * FROM approvals WHERE status=? ORDER BY requested_at DESC LIMIT ?",
                    (status.value, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM approvals ORDER BY requested_at DESC LIMIT ?", (limit,)
                ).fetchall()
        return [_approval_from_row(row) for row in rows]

    def decide_approval(
        self,
        approval_id: str,
        status: ApprovalStatus,
        decided_by: str,
        note: str = "",
    ) -> bool:
        if status is ApprovalStatus.PENDING:
            raise ValueError("decision must be approved or rejected")
        with self._write_lock, self._connect() as conn:
            cur = conn.execute(
                "UPDATE approvals SET status=?, decided_at=?, decided_by=?, decision_note=?"
                " WHERE approval_id=? AND status='pending'",
                (status.value, utcnow_iso(), decided_by, note, approval_id),
            )
            return cur.rowcount == 1

    # ---------------------------------------------------------------- refunds
    def create_refund(
        self,
        *,
        refund_id: str,
        task_id: str,
        user_id: str,
        customer_id: str,
        invoice_id: str,
        amount_inr: float,
        reason: str,
    ) -> dict[str, Any]:
        with self._write_lock, self._connect() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO refunds
                    (refund_id, task_id, user_id, customer_id, invoice_id, amount_inr,
                     currency, reason, status, created_at)
                VALUES (?, ?, ?, ?, ?, ?, 'INR', ?, 'executed', ?)
                """,
                (refund_id, task_id, user_id, customer_id, invoice_id, amount_inr, reason, utcnow_iso()),
            )
            row = conn.execute("SELECT * FROM refunds WHERE refund_id=?", (refund_id,)).fetchone()
        assert row is not None
        return dict(row)

    def get_refund(self, refund_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM refunds WHERE refund_id=?", (refund_id,)).fetchone()
        return dict(row) if row else None

    def refunded_total(self, invoice_id: str) -> float:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COALESCE(SUM(amount_inr), 0) AS total FROM refunds"
                " WHERE invoice_id=? AND status='executed'",
                (invoice_id,),
            ).fetchone()
        return float(row["total"] or 0.0)

    def list_refunds(self, user_id: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if user_id:
                rows = conn.execute(
                    "SELECT * FROM refunds WHERE user_id=? ORDER BY created_at DESC LIMIT ?",
                    (user_id, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM refunds ORDER BY created_at DESC LIMIT ?", (limit,)
                ).fetchall()
        return [dict(row) for row in rows]

    # ------------------------------------------------------------- case notes
    def add_case_note(self, case_id: str, user_id: str, task_id: str, note: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO case_notes (case_id, user_id, task_id, note, created_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (case_id, user_id, task_id, note, utcnow_iso()),
            )

    def list_case_notes(self, case_id: str, limit: int = 100) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM case_notes WHERE case_id=? ORDER BY id ASC LIMIT ?",
                (case_id, limit),
            ).fetchall()
        return [dict(row) for row in rows]

    # ------------------------------------------------------------------- jobs
    def enqueue_job(
        self,
        *,
        job_id: str,
        idempotency_key: str,
        job_type: str,
        payload: dict[str, Any],
        max_attempts: int,
    ) -> tuple[JobRecord, bool]:
        now = utcnow_iso()
        with self._write_lock, self._connect() as conn:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO jobs
                    (job_id, idempotency_key, job_type, payload, status, attempts,
                     max_attempts, next_run_at, created_at, updated_at)
                VALUES (?, ?, ?, ?, 'pending', 0, ?, ?, ?, ?)
                """,
                (
                    job_id,
                    idempotency_key,
                    job_type,
                    json.dumps(payload, default=str),
                    max_attempts,
                    now,
                    now,
                    now,
                ),
            )
            created = cur.rowcount == 1
            row = conn.execute(
                "SELECT * FROM jobs WHERE idempotency_key=?", (idempotency_key,)
            ).fetchone()
        assert row is not None
        return self._job_with_history(row), created

    def get_job(self, job_id: str) -> JobRecord | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()
        return self._job_with_history(row) if row else None

    def get_job_by_key(self, key: str) -> JobRecord | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE idempotency_key=?", (key,)).fetchone()
        return self._job_with_history(row) if row else None

    def list_jobs(
        self, status: str | None = None, limit: int = 100, include_history: bool = False
    ) -> list[JobRecord]:
        with self._connect() as conn:
            if status:
                rows = conn.execute(
                    "SELECT * FROM jobs WHERE status=? ORDER BY created_at DESC LIMIT ?",
                    (status, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM jobs ORDER BY created_at DESC LIMIT ?", (limit,)
                ).fetchall()
        if include_history:
            return [self._job_with_history(row) for row in rows]
        return [_job_from_row(row) for row in rows]

    def claim_due_job(self, now: str | None = None) -> tuple[JobRecord, int] | None:
        now = now or utcnow_iso()
        with self._write_lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM jobs WHERE status='pending' AND next_run_at<=?"
                " ORDER BY created_at ASC LIMIT 1",
                (now,),
            ).fetchone()
            if row is None:
                conn.commit()
                return None
            attempt_number = int(row["attempts"]) + 1
            conn.execute(
                "UPDATE jobs SET status='running', attempts=?, updated_at=? WHERE job_id=?",
                (attempt_number, now, row["job_id"]),
            )
            conn.execute(
                "INSERT INTO job_attempts (job_id, attempt_number, status, started_at)"
                " VALUES (?, ?, 'running', ?)",
                (row["job_id"], attempt_number, now),
            )
            conn.commit()
        job = self.get_job(row["job_id"])
        assert job is not None
        return job, attempt_number

    def complete_job(
        self, job_id: str, attempt_number: int, result: dict[str, Any]
    ) -> JobRecord:
        now = utcnow_iso()
        with self._write_lock, self._connect() as conn:
            conn.execute(
                "UPDATE jobs SET status='succeeded', result=?, last_error=NULL, updated_at=?"
                " WHERE job_id=?",
                (json.dumps(result, default=str), now, job_id),
            )
            conn.execute(
                "UPDATE job_attempts SET status='succeeded', finished_at=?"
                " WHERE job_id=? AND attempt_number=?",
                (now, job_id, attempt_number),
            )
        job = self.get_job(job_id)
        assert job is not None
        return job

    def fail_job(
        self,
        job_id: str,
        attempt_number: int,
        error: str,
        retry_delay_seconds: float,
    ) -> JobRecord:
        now = utcnow_iso()
        with self._write_lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()
            if row is None:
                raise KeyError(job_id)
            terminal = int(row["attempts"]) >= int(row["max_attempts"])
            new_status = "dead_letter" if terminal else "pending"
            next_run = now if terminal else iso_after(now, retry_delay_seconds)
            conn.execute(
                "UPDATE jobs SET status=?, next_run_at=?, last_error=?, updated_at=?"
                " WHERE job_id=?",
                (new_status, next_run, error[:1000], now, job_id),
            )
            conn.execute(
                "UPDATE job_attempts SET status='failed', error=?, finished_at=?"
                " WHERE job_id=? AND attempt_number=?",
                (error[:1000], now, job_id, attempt_number),
            )
        job = self.get_job(job_id)
        assert job is not None
        return job

    def requeue_job(self, job_id: str, reset_attempts: bool = True) -> JobRecord:
        now = utcnow_iso()
        with self._write_lock, self._connect() as conn:
            row = conn.execute("SELECT status FROM jobs WHERE job_id=?", (job_id,)).fetchone()
            if row is None:
                raise KeyError(job_id)
            if reset_attempts:
                conn.execute(
                    "UPDATE jobs SET status='pending', attempts=0, next_run_at=?,"
                    " last_error=NULL, updated_at=? WHERE job_id=?",
                    (now, now, job_id),
                )
            else:
                conn.execute(
                    "UPDATE jobs SET status='pending', next_run_at=?, updated_at=? WHERE job_id=?",
                    (now, now, job_id),
                )
        job = self.get_job(job_id)
        assert job is not None
        return job

    def job_counts(self) -> dict[str, int]:
        with self._connect() as conn:
            rows = conn.execute("SELECT status, COUNT(*) AS n FROM jobs GROUP BY status").fetchall()
        return {row["status"]: int(row["n"]) for row in rows}

    def _job_with_history(self, row: sqlite3.Row) -> JobRecord:
        with self._connect() as conn:
            attempts = conn.execute(
                "SELECT * FROM job_attempts WHERE job_id=? ORDER BY attempt_number ASC",
                (row["job_id"],),
            ).fetchall()
        job = _job_from_row(row)
        job.attempts_history = [
            JobAttempt(
                job_id=a["job_id"],
                attempt_number=a["attempt_number"],
                status=a["status"],
                error=a["error"],
                started_at=a["started_at"],
                finished_at=a["finished_at"],
            )
            for a in attempts
        ]
        return job


    # --------------------------------------------------------------- test util
    def clear_business_tables(self) -> None:
        """Clear business rows between isolated evaluation runs.

        Used only with a temporary evaluation database (never by the API). The
        LangGraph checkpoint file is separate; evaluation task/thread ids are
        unique, so stale checkpoints cannot be resumed by a later task.
        """
        with self._write_lock, self._connect() as conn:
            for table in (
                "refunds",
                "approvals",
                "memory_facts",
                "case_notes",
                "task_events",
                "tasks",
            ):
                conn.execute(f"DELETE FROM {table}")


# --------------------------------------------------------------------- mappers
def _task_from_row(row: sqlite3.Row) -> TaskRecord:
    return TaskRecord(
        task_id=row["task_id"],
        thread_id=row["thread_id"],
        trace_id=row["trace_id"],
        user_id=row["user_id"],
        case_id=row["case_id"],
        request=row["request"],
        status=TaskStatus(row["status"]),
        route=row["route"],
        worker=row["worker"],
        final_response=row["final_response"] or "",
        clarification_question=row["clarification_question"],
        pending_approval_id=row["pending_approval_id"],
        provider=row["provider"],
        step_count=int(row["step_count"]),
        max_steps=int(row["max_steps"]),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _memory_from_row(row: sqlite3.Row) -> MemoryFact:
    return MemoryFact(
        fact_id=row["fact_id"],
        user_id=row["user_id"],
        case_id=row["scope"] or None,
        key=row["key"],
        value=row["value"],
        category=row["category"],
        source_task_id=row["source_task_id"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _approval_from_row(row: sqlite3.Row) -> ApprovalRecord:
    return ApprovalRecord(
        approval_id=row["approval_id"],
        task_id=row["task_id"],
        thread_id=row["thread_id"],
        user_id=row["user_id"],
        case_id=row["case_id"],
        action_type=row["action_type"],
        amount_inr=row["amount_inr"],
        currency=row["currency"],
        reason=row["reason"],
        context=_json_load(row["context"]),
        status=ApprovalStatus(row["status"]),
        requested_at=row["requested_at"],
        decided_at=row["decided_at"],
        decided_by=row["decided_by"],
        decision_note=row["decision_note"],
    )


def _job_from_row(row: sqlite3.Row) -> JobRecord:
    return JobRecord(
        job_id=row["job_id"],
        idempotency_key=row["idempotency_key"],
        job_type=row["job_type"],
        payload=_json_load(row["payload"]),
        status=row["status"],
        attempts=int(row["attempts"]),
        max_attempts=int(row["max_attempts"]),
        next_run_at=row["next_run_at"],
        last_error=row["last_error"],
        result=_json_load(row["result"]) if row["result"] else None,
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _json_load(value: str | None) -> dict[str, Any]:
    if not value:
        return {}
    try:
        parsed = json.loads(value)
        return parsed if isinstance(parsed, dict) else {"value": parsed}
    except json.JSONDecodeError:
        return {"raw": value}
