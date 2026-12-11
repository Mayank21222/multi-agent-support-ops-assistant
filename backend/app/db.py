"""SQLite persistence for tasks, events, memory, approvals, refunds and jobs.

The LangGraph checkpointer has its own SQLite file. This database stores the
business record. Both are local-first; PostgreSQL/Redis are optional production
adapters documented in the README.

The schema is migrated in place on startup. ``CREATE TABLE IF NOT EXISTS``
alone cannot add columns to an existing demo database, so ``_migrate`` checks
``PRAGMA table_info`` and adds the columns introduced by later versions.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator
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
CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    applied_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS tasks (
    task_id TEXT PRIMARY KEY,
    thread_id TEXT NOT NULL,
    trace_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    case_id TEXT NOT NULL,
    request TEXT NOT NULL,
    request_preview TEXT NOT NULL DEFAULT '',
    idempotency_key TEXT,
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
CREATE UNIQUE INDEX IF NOT EXISTS idx_tasks_idempotency ON tasks(user_id, idempotency_key)
    WHERE idempotency_key IS NOT NULL;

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
    confidence REAL NOT NULL DEFAULT 1.0,
    source_task_id TEXT,
    expires_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(user_id, scope, key)
);
CREATE INDEX IF NOT EXISTS idx_memory_user ON memory_facts(user_id, scope);

CREATE TABLE IF NOT EXISTS app_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS memory_fact_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id TEXT NOT NULL,
    scope TEXT NOT NULL DEFAULT '',
    key TEXT NOT NULL,
    value TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT 'general',
    confidence REAL NOT NULL DEFAULT 1.0,
    source_task_id TEXT,
    replaced_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_memory_history ON memory_fact_history(user_id, key, id);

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
    expires_at TEXT,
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
CREATE INDEX IF NOT EXISTS idx_refunds_user ON refunds(user_id, created_at);

CREATE TABLE IF NOT EXISTS case_notes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    case_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    note TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_notes_case ON case_notes(case_id, id);

CREATE TABLE IF NOT EXISTS idempotency_keys (
    key TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT
);

CREATE TABLE IF NOT EXISTS jobs (
    job_id TEXT PRIMARY KEY,
    idempotency_key TEXT NOT NULL UNIQUE,
    job_type TEXT NOT NULL,
    payload TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 3,
    next_run_at TEXT NOT NULL,
    lease_expires_at TEXT,
    worker_id TEXT,
    last_error TEXT,
    result TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_jobs_due ON jobs(status, next_run_at);
CREATE INDEX IF NOT EXISTS idx_jobs_lease ON jobs(status, lease_expires_at);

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

CREATE TABLE IF NOT EXISTS audit_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    target TEXT,
    detail TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_audit_created ON audit_events(created_at DESC);

CREATE TABLE IF NOT EXISTS rate_limits (
    bucket TEXT PRIMARY KEY,
    window_start REAL NOT NULL,
    hits INTEGER NOT NULL
);

-- Optional in-app accounts. A customer profile can belong to at most one
-- account, so two signed-in people never share one customer's requests. The
-- guest demo path does not use this table at all.
CREATE TABLE IF NOT EXISTS accounts (
    user_id TEXT PRIMARY KEY,
    email TEXT NOT NULL UNIQUE,
    display_name TEXT NOT NULL,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'admin',
    customer_id TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL,
    last_login_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_accounts_customer ON accounts(customer_id);
"""


class AccountExistsError(Exception):
    """Raised when an email or customer profile is already claimed."""

    def __init__(self, field: str, message: str):
        super().__init__(message)
        self.field = field
        self.message = message


class RefundLimitError(Exception):
    """Raised when an atomic refund insert would violate a server-side limit."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class Database:
    # A continuation key only needs to outlive a paused conversation. Pruning
    # keeps the table bounded without losing a realistic retry window.
    IDEMPOTENCY_RETENTION_DAYS = 30

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._write_lock = threading.RLock()
        # Optional cross-instance mirror hooks, installed by Runtime. They are
        # called outside the write lock so a slow network ledger cannot block
        # local database writers.
        self.on_approval_created: Callable[[ApprovalRecord], None] | None = None
        self.on_approval_decided: Callable[[str, ApprovalStatus], None] | None = None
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

    def get_meta(self, key: str) -> str | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT value FROM app_meta WHERE key=?", (key,)
            ).fetchone()
        return str(row["value"]) if row else None

    def set_meta(self, key: str, value: str) -> None:
        with self._write_lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO app_meta (key, value, updated_at) VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
                """,
                (key, value, utcnow_iso()),
            )

    def hit_rate_limit(
        self, bucket: str, *, limit: int, window_seconds: float = 60.0
    ) -> bool:
        """Count one request in a fixed window shared by every local process.

        The in-process bucket in ``main.py`` protects a single server, but a
        local deployment started with ``uvicorn --workers N`` would otherwise
        get N times the configured budget. A short ``BEGIN IMMEDIATE``
        transaction makes the check-and-increment atomic across processes.
        Returns ``True`` when the caller is over budget.
        """
        if limit <= 0:
            return False
        now = time.time()
        with self._write_lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT window_start, hits FROM rate_limits WHERE bucket=?",
                (bucket,),
            ).fetchone()
            if row is None or now - float(row["window_start"]) >= window_seconds:
                conn.execute(
                    """
                    INSERT INTO rate_limits (bucket, window_start, hits)
                    VALUES (?, ?, 1)
                    ON CONFLICT(bucket) DO UPDATE
                        SET window_start=excluded.window_start, hits=1
                    """,
                    (bucket, now),
                )
                # Drop buckets that can no longer be in any active window so a
                # long-running demo does not accumulate one row per client IP.
                conn.execute(
                    "DELETE FROM rate_limits WHERE window_start < ?",
                    (now - max(window_seconds * 10, 600.0),),
                )
                return False
            if int(row["hits"]) >= limit:
                return True
            conn.execute(
                "UPDATE rate_limits SET hits=hits+1 WHERE bucket=?", (bucket,)
            )
        return False

    def initialize(self) -> None:
        # Keep a one-generation backup before touching the schema so a failed
        # migration does not destroy the only copy of a demo database.
        try:
            if self.path.exists() and self.path.stat().st_size > 0:
                backup = self.path.with_suffix(self.path.suffix + ".bak")
                # Use SQLite's online backup API rather than copying the main
                # file. In WAL mode committed pages can still live in ``-wal``,
                # so a plain file copy can silently omit the newest data (or
                # capture a torn snapshot). ``backup`` checkpoints through the
                # engine and produces a single, consistent file.
                source = sqlite3.connect(self.path)
                target = sqlite3.connect(backup)
                try:
                    source.backup(target)
                finally:
                    target.close()
                    source.close()
        except (OSError, sqlite3.Error):
            pass
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(SCHEMA)
            self._migrate(conn)
            conn.execute(
                "DELETE FROM idempotency_keys WHERE created_at < ?",
                (
                    iso_after(
                        utcnow_iso(), -self.IDEMPOTENCY_RETENTION_DAYS * 86400
                    ),
                ),
            )
            # Fail loudly on corruption instead of serving partial data.
            integrity = conn.execute("PRAGMA integrity_check").fetchone()
            if integrity is None or str(integrity[0]).lower() != "ok":
                raise RuntimeError(f"SQLite integrity check failed: {integrity}")

    @staticmethod
    def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
        return {row["name"] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}

    def _migrate(self, conn: sqlite3.Connection) -> None:
        """Add columns introduced after the first demo schema, in place."""
        additions: dict[str, dict[str, str]] = {
            "tasks": {
                "request_preview": "TEXT NOT NULL DEFAULT ''",
                "idempotency_key": "TEXT",
            },
            "memory_facts": {
                "confidence": "REAL NOT NULL DEFAULT 1.0",
                "expires_at": "TEXT",
            },
            "approvals": {"expires_at": "TEXT"},
            "jobs": {
                "lease_expires_at": "TEXT",
                "worker_id": "TEXT",
            },
        }
        for table, columns in additions.items():
            existing = self._columns(conn, table)
            if not existing:
                continue
            for name, definition in columns.items():
                if name not in existing:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")
        conn.execute(
            "INSERT OR IGNORE INTO schema_migrations (version, applied_at) VALUES (?, ?)",
            (2, utcnow_iso()),
        )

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
                "request_preview",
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
                with self._write_lock, self._connect() as conn:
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
                "request_preview": fields.get("request_preview", ""),
                "idempotency_key": fields.get("idempotency_key"),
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
            with self._write_lock, self._connect() as conn:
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

    def find_task_by_idempotency(self, user_id: str, key: str) -> TaskRecord | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM tasks WHERE user_id=? AND idempotency_key=? LIMIT 1",
                (user_id, key),
            ).fetchone()
        return _task_from_row(row) if row else None

    @staticmethod
    def _idempotency_storage_key(user_id: str, key: str) -> str:
        # The table predates per-user idempotency. Namespacing the stored key
        # keeps two customers from colliding on a client-chosen value without a
        # destructive primary-key migration.
        return f"{user_id}\x1f{key}"

    def find_idempotency_task(self, user_id: str, key: str) -> str | None:
        """Return the task a continuation key already produced, if any.

        New tasks keep their key on the task row (the unique index makes that
        race-safe). A conversation can be continued many times, so those keys
        need their own table rather than one column per task.
        """
        stored = self._idempotency_storage_key(user_id, key)
        with self._connect() as conn:
            row = conn.execute(
                "SELECT task_id FROM idempotency_keys WHERE key=?", (stored,)
            ).fetchone()
        return str(row["task_id"]) if row else None

    def record_idempotency(self, user_id: str, key: str, task_id: str) -> str:
        """Remember that a continuation key belongs to ``task_id``."""
        stored = self._idempotency_storage_key(user_id, key)
        with self._write_lock, self._connect() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO idempotency_keys (key, task_id, user_id, created_at)"
                " VALUES (?, ?, ?, ?)",
                (stored, task_id, user_id, utcnow_iso()),
            )
            row = conn.execute(
                "SELECT task_id FROM idempotency_keys WHERE key=?", (stored,)
            ).fetchone()
        return str(row["task_id"]) if row else task_id

    def thread_ids_for_user(self, user_id: str) -> list[str]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT DISTINCT thread_id FROM tasks WHERE user_id=?", (user_id,)
            ).fetchall()
        return [str(row["thread_id"]) for row in rows]

    def list_tasks(
        self,
        limit: int = 50,
        user_id: str | None = None,
        *,
        offset: int = 0,
        status: str | None = None,
    ) -> list[TaskRecord]:
        clauses: list[str] = []
        params: list[Any] = []
        if user_id:
            clauses.append("user_id=?")
            params.append(user_id)
        if status:
            clauses.append("status=?")
            params.append(status)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        params.extend([limit, max(0, offset)])
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM tasks{where} ORDER BY created_at DESC LIMIT ? OFFSET ?",
                params,
            ).fetchall()
        return [_task_from_row(row) for row in rows]

    def count_tasks(self, user_id: str | None = None) -> int:
        with self._connect() as conn:
            if user_id:
                row = conn.execute("SELECT COUNT(*) AS n FROM tasks WHERE user_id=?", (user_id,)).fetchone()
            else:
                row = conn.execute("SELECT COUNT(*) AS n FROM tasks").fetchone()
        return int(row["n"])

    def delete_task_data(self, task_id: str) -> int:
        """Delete one task's business rows, but never an audit-in-progress."""
        with self._write_lock, self._connect() as conn:
            deleted = 0
            for statement, params in (
                ("DELETE FROM task_events WHERE task_id=?", (task_id,)),
                ("DELETE FROM case_notes WHERE task_id=?", (task_id,)),
                ("DELETE FROM approvals WHERE task_id=?", (task_id,)),
                ("DELETE FROM refunds WHERE task_id=?", (task_id,)),
                ("DELETE FROM idempotency_keys WHERE task_id=?", (task_id,)),
                ("DELETE FROM tasks WHERE task_id=?", (task_id,)),
            ):
                deleted += conn.execute(statement, params).rowcount
        return deleted

    # ----------------------------------------------------------------- events
    def add_event(
        self, task_id: str, trace_id: str, event: str, payload: dict[str, Any] | None = None
    ) -> None:
        with self._write_lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO task_events (task_id, trace_id, event, payload, created_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (task_id, trace_id, event, json.dumps(payload or {}, default=str), utcnow_iso()),
            )

    def add_audit(self, actor: str, action: str, target: str | None = None, detail: dict[str, Any] | None = None) -> None:
        with self._write_lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO audit_events (actor, action, target, detail, created_at) VALUES (?, ?, ?, ?, ?)",
                (actor, action, target, json.dumps(detail or {}, default=str), utcnow_iso()),
            )

    def list_audit(self, limit: int = 100, offset: int = 0) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM audit_events ORDER BY id DESC LIMIT ? OFFSET ?",
                (limit, max(0, offset)),
            ).fetchall()
        return [
            {
                "id": row["id"],
                "actor": row["actor"],
                "action": row["action"],
                "target": row["target"],
                "detail": _json_load(row["detail"]),
                "created_at": row["created_at"],
            }
            for row in rows
        ]

    def export_snapshot(self) -> dict[str, Any]:
        """Return a JSON-serialisable snapshot of all business tables."""
        with self._connect() as conn:
            def rows(table: str) -> list[dict[str, Any]]:
                return [dict(r) for r in conn.execute(f"SELECT * FROM {table}").fetchall()]
            return {
                "tasks": rows("tasks"),
                "task_events": rows("task_events"),
                "memory_facts": rows("memory_facts"),
                "memory_fact_history": rows("memory_fact_history"),
                "approvals": rows("approvals"),
                "refunds": rows("refunds"),
                "case_notes": rows("case_notes"),
                "jobs": rows("jobs"),
                "job_attempts": rows("job_attempts"),
                "idempotency_keys": rows("idempotency_keys"),
                "audit_events": rows("audit_events"),
                "app_meta": rows("app_meta"),
            }

    def import_snapshot(self, snapshot: dict[str, Any]) -> dict[str, int]:
        """Best-effort restore of a previously exported snapshot."""
        counts: dict[str, int] = {}
        with self._write_lock, self._connect() as conn:
            for table, rows in (snapshot or {}).items():
                if not isinstance(rows, list) or not rows:
                    counts[table] = 0
                    continue
                if table not in {
                    "tasks",
                    "task_events",
                    "memory_facts",
                    "memory_fact_history",
                    "approvals",
                    "refunds",
                    "case_notes",
                    "jobs",
                    "job_attempts",
                    "idempotency_keys",
                    "audit_events",
                    "app_meta",
                }:
                    counts[table] = 0
                    continue
                # Never trust column names from the uploaded JSON: validate
                # them against the real schema and quote them. Table names are
                # already restricted by the whitelist above.
                allowed = {
                    str(column["name"])
                    for column in conn.execute(f"PRAGMA table_info({table})").fetchall()
                }
                cols = [k for k in rows[0].keys() if isinstance(k, str) and k in allowed]
                if not cols:
                    counts[table] = 0
                    continue
                placeholders = ", ".join("?" for _ in cols)
                colnames = ", ".join(f'"{column}"' for column in cols)
                inserted = 0
                for row in rows:
                    try:
                        cursor = conn.execute(
                            f"INSERT OR IGNORE INTO {table} ({colnames}) VALUES ({placeholders})",
                            [row.get(c) for c in cols],
                        )
                        # INSERT OR IGNORE reports 0 for a duplicate, so the
                        # restore count reflects rows actually written.
                        inserted += max(0, cursor.rowcount)
                    except sqlite3.Error:
                        pass
                counts[table] = inserted
        return counts

    def list_events(self, task_id: str, limit: int = 500, offset: int = 0) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM task_events WHERE task_id=? ORDER BY id ASC LIMIT ? OFFSET ?",
                (task_id, limit, max(0, offset)),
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
        confidence: float = 1.0,
        source_task_id: str | None = None,
        expires_at: str | None = None,
        max_facts: int | None = None,
    ) -> MemoryFact:
        scope = case_id or ""
        now = utcnow_iso()
        with self._write_lock, self._connect() as conn:
            previous = conn.execute(
                "SELECT * FROM memory_facts WHERE user_id=? AND scope=? AND key=?",
                (user_id, scope, key),
            ).fetchone()
            if previous is not None and (
                previous["value"] != value
                or previous["category"] != category
                or abs(float(previous["confidence"]) - float(confidence)) > 1e-9
            ):
                conn.execute(
                    """
                    INSERT INTO memory_fact_history
                        (user_id, scope, key, value, category, confidence, source_task_id, replaced_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        user_id,
                        scope,
                        key,
                        previous["value"],
                        previous["category"],
                        previous["confidence"],
                        previous["source_task_id"],
                        now,
                    ),
                )
            conn.execute(
                """
                INSERT INTO memory_facts
                    (user_id, scope, key, value, category, confidence, source_task_id,
                     expires_at, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id, scope, key) DO UPDATE SET
                    value=excluded.value,
                    category=excluded.category,
                    confidence=excluded.confidence,
                    source_task_id=excluded.source_task_id,
                    expires_at=excluded.expires_at,
                    updated_at=excluded.updated_at
                """,
                (
                    user_id,
                    scope,
                    key,
                    value,
                    category,
                    float(confidence),
                    source_task_id,
                    expires_at,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM memory_facts WHERE user_id=? AND scope=? AND key=?",
                (user_id, scope, key),
            ).fetchone()
            if max_facts is not None:
                self._prune_memory_locked(conn, user_id, max_facts)
        assert row is not None
        return _memory_from_row(row)

    @staticmethod
    def _prune_memory_locked(conn: sqlite3.Connection, user_id: str, max_facts: int) -> None:
        count = conn.execute(
            "SELECT COUNT(*) AS n FROM memory_facts WHERE user_id=?", (user_id,)
        ).fetchone()["n"]
        if int(count) > max_facts:
            conn.execute(
                "DELETE FROM memory_facts WHERE fact_id IN ("
                " SELECT fact_id FROM memory_facts WHERE user_id=?"
                " ORDER BY updated_at ASC LIMIT ?)",
                (user_id, int(count) - max_facts),
            )

    def recall(
        self,
        user_id: str,
        *,
        query: str | None = None,
        case_id: str | None = None,
        include_global: bool = True,
        all_scopes: bool = False,
        limit: int = 50,
        now: str | None = None,
    ) -> list[MemoryFact]:
        now = now or utcnow_iso()
        clauses = ["user_id=?", "(expires_at IS NULL OR expires_at > ?)"]
        params: list[Any] = [user_id, now]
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

    def get_facts_by_ids(self, user_id: str, fact_ids: list[int]) -> list[MemoryFact]:
        if not fact_ids:
            return []
        placeholders = ", ".join("?" for _ in fact_ids)
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM memory_facts WHERE user_id=? AND fact_id IN ({placeholders})",
                [user_id, *fact_ids],
            ).fetchall()
        return [_memory_from_row(row) for row in rows]

    def update_memory(
        self,
        user_id: str,
        key: str,
        value: str,
        *,
        case_id: str | None = None,
        category: str | None = None,
        confidence: float | None = None,
        expires_at: str | None = None,
    ) -> MemoryFact | None:
        scope = case_id or ""
        assignments = ["value=?", "updated_at=?"]
        params: list[Any] = [value, utcnow_iso()]
        if category is not None:
            assignments.append("category=?")
            params.append(category)
        if confidence is not None:
            assignments.append("confidence=?")
            params.append(float(confidence))
        if expires_at is not None:
            assignments.append("expires_at=?")
            params.append(expires_at)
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

    def memory_count(self, user_id: str | None = None) -> int:
        with self._connect() as conn:
            if user_id:
                row = conn.execute(
                    "SELECT COUNT(*) AS n FROM memory_facts WHERE user_id=?", (user_id,)
                ).fetchone()
            else:
                row = conn.execute("SELECT COUNT(*) AS n FROM memory_facts").fetchone()
        return int(row["n"])

    def memory_history(self, user_id: str, key: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if key:
                rows = conn.execute(
                    "SELECT * FROM memory_fact_history WHERE user_id=? AND key=?"
                    " ORDER BY id DESC LIMIT ?",
                    (user_id, key, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM memory_fact_history WHERE user_id=? ORDER BY id DESC LIMIT ?",
                    (user_id, limit),
                ).fetchall()
        return [dict(row) for row in rows]

    def prune_memory(self, user_id: str, max_facts: int) -> int:
        with self._write_lock, self._connect() as conn:
            before = self.memory_count(user_id)
            self._prune_memory_locked(conn, user_id, max_facts)
            after = conn.execute(
                "SELECT COUNT(*) AS n FROM memory_facts WHERE user_id=?", (user_id,)
            ).fetchone()["n"]
        return max(0, before - int(after))

    # --------------------------------------------------------------- approvals
    def create_approval(self, approval: ApprovalRecord) -> ApprovalRecord:
        created = False
        with self._write_lock, self._connect() as conn:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO approvals
                    (approval_id, task_id, thread_id, user_id, case_id, action_type,
                     amount_inr, currency, reason, context, status, requested_at,
                     expires_at, decided_at, decided_by, decision_note)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                    approval.expires_at,
                    approval.decided_at,
                    approval.decided_by,
                    approval.decision_note,
                ),
            )
            created = cur.rowcount == 1
        result = self.get_approval(approval.approval_id)
        assert result is not None
        if created and self.on_approval_created is not None:
            self.on_approval_created(result)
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
        self,
        status: ApprovalStatus | None = None,
        limit: int = 100,
        *,
        user_id: str | None = None,
        offset: int = 0,
    ) -> list[ApprovalRecord]:
        clauses: list[str] = []
        params: list[Any] = []
        if status:
            clauses.append("status=?")
            params.append(status.value)
        if user_id:
            clauses.append("user_id=?")
            params.append(user_id)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        params.extend([limit, max(0, offset)])
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM approvals{where} ORDER BY requested_at DESC LIMIT ? OFFSET ?",
                params,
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
            changed = cur.rowcount == 1
        if changed and self.on_approval_decided is not None:
            self.on_approval_decided(approval_id, status)
        return changed

    def expire_stale_approvals(self, now: str | None = None) -> int:
        now = now or utcnow_iso()
        with self._write_lock, self._connect() as conn:
            expired = [
                str(row["approval_id"])
                for row in conn.execute(
                    "SELECT approval_id FROM approvals WHERE status='pending'"
                    " AND expires_at IS NOT NULL AND expires_at <= ?",
                    (now,),
                ).fetchall()
            ]
            conn.execute(
                "UPDATE approvals SET status='rejected', decided_at=?, decided_by='system',"
                " decision_note='Approval expired before a reviewer decided.'"
                " WHERE status='pending' AND expires_at IS NOT NULL AND expires_at <= ?",
                (now, now),
            )
        if self.on_approval_decided is not None:
            for approval_id in expired:
                self.on_approval_decided(approval_id, ApprovalStatus.REJECTED)
        return len(expired)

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

    def create_refund_atomic(
        self,
        *,
        refund_id: str,
        task_id: str,
        user_id: str,
        customer_id: str,
        invoice_id: str,
        amount_inr: float,
        reason: str,
        invoice_amount_inr: float,
        daily_limit_inr: float | None = None,
        daily_since_iso: str | None = None,
    ) -> dict[str, Any]:
        """Insert a refund only if every limit still holds, atomically.

        Checking "remaining refundable" and then inserting in two separate
        connections lets two concurrent approvals over-refund the same invoice.
        Both checks and the insert now run inside one ``BEGIN IMMEDIATE``
        transaction, so SQLite serialises the writers. Repeating the same
        deterministic refund id is idempotent and returns the existing row.
        """
        with self._write_lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT * FROM refunds WHERE refund_id=?", (refund_id,)
            ).fetchone()
            if existing is not None:
                return dict(existing)
            refunded = conn.execute(
                "SELECT COALESCE(SUM(amount_inr), 0) AS total FROM refunds"
                " WHERE invoice_id=? AND status='executed'",
                (invoice_id,),
            ).fetchone()
            remaining = float(invoice_amount_inr) - float(refunded["total"] or 0.0)
            if amount_inr > remaining + 1e-9:
                raise RefundLimitError(
                    "amount_exceeds_refundable",
                    f"Only ₹{max(remaining, 0.0):.2f} remains refundable for {invoice_id}.",
                )
            if daily_limit_inr is not None and daily_since_iso:
                daily = conn.execute(
                    "SELECT COALESCE(SUM(amount_inr), 0) AS total FROM refunds"
                    " WHERE user_id=? AND status='executed' AND created_at >= ?",
                    (user_id, daily_since_iso),
                ).fetchone()
                if float(daily["total"] or 0.0) + amount_inr > daily_limit_inr + 1e-9:
                    raise RefundLimitError(
                        "daily_limit_exceeded",
                        f"Refund would exceed the ₹{daily_limit_inr:.2f} daily limit.",
                    )
            conn.execute(
                """
                INSERT INTO refunds
                    (refund_id, task_id, user_id, customer_id, invoice_id, amount_inr,
                     currency, reason, status, created_at)
                VALUES (?, ?, ?, ?, ?, ?, 'INR', ?, 'executed', ?)
                """,
                (
                    refund_id,
                    task_id,
                    user_id,
                    customer_id,
                    invoice_id,
                    amount_inr,
                    reason,
                    utcnow_iso(),
                ),
            )
            row = conn.execute(
                "SELECT * FROM refunds WHERE refund_id=?", (refund_id,)
            ).fetchone()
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

    def refunded_total_for_user_since(self, user_id: str, since_iso: str) -> float:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COALESCE(SUM(amount_inr), 0) AS total FROM refunds"
                " WHERE user_id=? AND status='executed' AND created_at >= ?",
                (user_id, since_iso),
            ).fetchone()
        return float(row["total"] or 0.0)

    def list_refunds(
        self, user_id: str | None = None, limit: int = 100, *, offset: int = 0
    ) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if user_id:
                rows = conn.execute(
                    "SELECT * FROM refunds WHERE user_id=? ORDER BY created_at DESC LIMIT ? OFFSET ?",
                    (user_id, limit, max(0, offset)),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM refunds ORDER BY created_at DESC LIMIT ? OFFSET ?",
                    (limit, max(0, offset)),
                ).fetchall()
        return [dict(row) for row in rows]

    def list_refunds_for_task(self, task_id: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM refunds WHERE task_id=? ORDER BY created_at DESC",
                (task_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    # ------------------------------------------------------------- case notes
    def add_case_note(self, case_id: str, user_id: str, task_id: str, note: str) -> None:
        with self._write_lock, self._connect() as conn:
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
            existing = conn.execute(
                "SELECT * FROM jobs WHERE idempotency_key=?", (idempotency_key,)
            ).fetchone()
            if existing is not None:
                if existing["job_type"] != job_type:
                    raise ValueError(
                        "idempotency_key already belongs to a different job type"
                    )
                return self._job_with_history(existing), False
            try:
                conn.execute(
                    """
                    INSERT INTO jobs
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
            except sqlite3.IntegrityError:
                # A different process inserted the same key between our SELECT
                # and INSERT. The unique index is the source of truth: return
                # the winner's job instead of leaking an IntegrityError as 500.
                existing = conn.execute(
                    "SELECT * FROM jobs WHERE idempotency_key=?", (idempotency_key,)
                ).fetchone()
                if existing is None:
                    raise
                if existing["job_type"] != job_type:
                    raise ValueError(
                        "idempotency_key already belongs to a different job type"
                    )
                return self._job_with_history(existing), False
            row = conn.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()
        assert row is not None
        return self._job_with_history(row), True

    def get_job(self, job_id: str) -> JobRecord | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()
        return self._job_with_history(row) if row else None

    def get_job_by_key(self, key: str) -> JobRecord | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE idempotency_key=?", (key,)).fetchone()
        return self._job_with_history(row) if row else None

    def list_jobs(
        self,
        status: str | None = None,
        limit: int = 100,
        include_history: bool = False,
        *,
        offset: int = 0,
    ) -> list[JobRecord]:
        with self._connect() as conn:
            if status:
                rows = conn.execute(
                    "SELECT * FROM jobs WHERE status=? ORDER BY created_at DESC LIMIT ? OFFSET ?",
                    (status, limit, max(0, offset)),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM jobs ORDER BY created_at DESC LIMIT ? OFFSET ?",
                    (limit, max(0, offset)),
                ).fetchall()
        if include_history:
            return [self._job_with_history(row) for row in rows]
        return [_job_from_row(row) for row in rows]

    def recover_stale_jobs(self, now: str | None = None) -> int:
        """Return expired running leases to the pending queue."""
        now = now or utcnow_iso()
        with self._write_lock, self._connect() as conn:
            cur = conn.execute(
                "UPDATE jobs SET status='pending', lease_expires_at=NULL, worker_id=NULL,"
                " last_error='Lease expired; job recovered for retry.', updated_at=?"
                " WHERE status='running' AND lease_expires_at IS NOT NULL AND lease_expires_at <= ?",
                (now, now),
            )
            return cur.rowcount

    def claim_due_job(
        self,
        now: str | None = None,
        *,
        worker_id: str = "local",
        lease_seconds: float = 300.0,
    ) -> tuple[JobRecord, int] | None:
        now = now or utcnow_iso()
        lease_expires = iso_after(now, lease_seconds)
        with self._write_lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            # Recover expired leases in the same transaction as the claim, so a
            # crashed worker's job becomes available instead of staying running.
            conn.execute(
                "UPDATE jobs SET status='pending', lease_expires_at=NULL, worker_id=NULL,"
                " last_error='Lease expired; job recovered for retry.', updated_at=?"
                " WHERE status='running' AND lease_expires_at IS NOT NULL AND lease_expires_at <= ?",
                (now, now),
            )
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
                "UPDATE jobs SET status='running', attempts=?, worker_id=?,"
                " lease_expires_at=?, updated_at=? WHERE job_id=?",
                (attempt_number, worker_id, lease_expires, now, row["job_id"]),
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

    def heartbeat_job(self, job_id: str, attempt_number: int, lease_seconds: float = 300.0) -> bool:
        with self._write_lock, self._connect() as conn:
            cur = conn.execute(
                "UPDATE jobs SET lease_expires_at=? WHERE job_id=? AND attempts=?"
                " AND status='running'",
                (iso_after(utcnow_iso(), lease_seconds), job_id, attempt_number),
            )
            return cur.rowcount == 1

    def complete_job(
        self, job_id: str, attempt_number: int, result: dict[str, Any]
    ) -> JobRecord:
        now = utcnow_iso()
        with self._write_lock, self._connect() as conn:
            cur = conn.execute(
                "UPDATE jobs SET status='succeeded', result=?, last_error=NULL,"
                " lease_expires_at=NULL, worker_id=NULL, updated_at=?"
                " WHERE job_id=? AND attempts=? AND status='running'",
                (json.dumps(result, default=str), now, job_id, attempt_number),
            )
            if cur.rowcount:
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
            # A stale worker must not overwrite a newer attempt.
            if int(row["attempts"]) != int(attempt_number) or row["status"] != "running":
                return self._job_with_history(row)
            terminal = int(row["attempts"]) >= int(row["max_attempts"])
            new_status = "dead_letter" if terminal else "pending"
            next_run = now if terminal else iso_after(now, retry_delay_seconds)
            conn.execute(
                "UPDATE jobs SET status=?, next_run_at=?, last_error=?, updated_at=?,"
                " lease_expires_at=NULL, worker_id=NULL WHERE job_id=?",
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
                    " last_error=NULL, lease_expires_at=NULL, worker_id=NULL, updated_at=?"
                    " WHERE job_id=?",
                    (now, now, job_id),
                )
            else:
                conn.execute(
                    "UPDATE jobs SET status='pending', next_run_at=?, lease_expires_at=NULL,"
                    " worker_id=NULL, updated_at=? WHERE job_id=?",
                    (now, now, job_id),
                )
        job = self.get_job(job_id)
        assert job is not None
        return job

    def job_counts(self) -> dict[str, int]:
        with self._connect() as conn:
            rows = conn.execute("SELECT status, COUNT(*) AS n FROM jobs GROUP BY status").fetchall()
        return {row["status"]: int(row["n"]) for row in rows}

    def stale_job_count(self, now: str | None = None) -> int:
        now = now or utcnow_iso()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM jobs WHERE status='running'"
                " AND lease_expires_at IS NOT NULL AND lease_expires_at <= ?",
                (now,),
            ).fetchone()
        return int(row["n"])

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

    # ------------------------------------------------------------ data rights
    def purge_user_data(self, user_id: str) -> dict[str, int]:
        """Delete a user's business rows (GDPR-style erasure helper)."""
        with self._write_lock, self._connect() as conn:
            task_ids = [
                row["task_id"]
                for row in conn.execute("SELECT task_id FROM tasks WHERE user_id=?", (user_id,)).fetchall()
            ]
            counts: dict[str, int] = {}
            if task_ids:
                placeholders = ", ".join("?" for _ in task_ids)
                for name, statement in (
                    ("events", f"DELETE FROM task_events WHERE task_id IN ({placeholders})"),
                    ("approvals", f"DELETE FROM approvals WHERE task_id IN ({placeholders})"),
                    ("refunds", f"DELETE FROM refunds WHERE task_id IN ({placeholders})"),
                    ("case_notes", f"DELETE FROM case_notes WHERE task_id IN ({placeholders})"),
                ):
                    counts[name] = conn.execute(statement, task_ids).rowcount
            counts["tasks"] = conn.execute("DELETE FROM tasks WHERE user_id=?", (user_id,)).rowcount
            # Also remove rows whose task was already gone, so erasure does not
            # depend on the task row still being present.
            counts["approvals"] = counts.get("approvals", 0) + conn.execute(
                "DELETE FROM approvals WHERE user_id=?", (user_id,)
            ).rowcount
            counts["refunds"] = counts.get("refunds", 0) + conn.execute(
                "DELETE FROM refunds WHERE user_id=?", (user_id,)
            ).rowcount
            counts["memory"] = conn.execute(
                "DELETE FROM memory_facts WHERE user_id=?", (user_id,)
            ).rowcount
            counts["memory_history"] = conn.execute(
                "DELETE FROM memory_fact_history WHERE user_id=?", (user_id,)
            ).rowcount
            counts["idempotency_keys"] = conn.execute(
                "DELETE FROM idempotency_keys WHERE user_id=?", (user_id,)
            ).rowcount
            counts["case_notes"] = counts.get("case_notes", 0) + conn.execute(
                "DELETE FROM case_notes WHERE user_id=?", (user_id,)
            ).rowcount
        return counts

    # -------------------------------------------------------------- accounts
    def create_account(
        self,
        *,
        user_id: str,
        email: str,
        display_name: str,
        password_hash: str,
        customer_id: str,
        role: str = "admin",
        now: str | None = None,
    ) -> dict[str, Any]:
        """Insert one account. ``email`` and ``customer_id`` are both unique."""
        stamp = now or utcnow_iso()
        with self._write_lock, self._connect() as conn:
            try:
                conn.execute(
                    """
                    INSERT INTO accounts
                        (user_id, email, display_name, password_hash, role, customer_id, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (user_id, email, display_name, password_hash, role, customer_id, stamp),
                )
            except sqlite3.IntegrityError as exc:
                text = str(exc).lower()
                field = "customer" if "customer_id" in text else "email"
                raise AccountExistsError(
                    field,
                    "That sample customer is already linked to an account."
                    if field == "customer"
                    else "An account with that email already exists.",
                ) from exc
        return self.get_account(user_id) or {}

    def get_account(self, user_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM accounts WHERE user_id=?", (user_id,)
            ).fetchone()
        return dict(row) if row else None

    def get_account_by_email(self, email: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM accounts WHERE email=?", (email,)
            ).fetchone()
        return dict(row) if row else None

    def claimed_customers(self) -> set[str]:
        with self._connect() as conn:
            rows = conn.execute("SELECT customer_id FROM accounts").fetchall()
        return {str(row["customer_id"]) for row in rows}

    def count_accounts(self) -> int:
        try:
            with self._connect() as conn:
                row = conn.execute("SELECT COUNT(*) AS n FROM accounts").fetchone()
            return int(row["n"]) if row else 0
        except sqlite3.Error:
            return 0

    def touch_account_login(self, user_id: str, now: str | None = None) -> None:
        with self._write_lock, self._connect() as conn:
            conn.execute(
                "UPDATE accounts SET last_login_at=? WHERE user_id=?",
                (now or utcnow_iso(), user_id),
            )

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
                "memory_fact_history",
                "case_notes",
                "task_events",
                "idempotency_keys",
                "tasks",
            ):
                conn.execute(f"DELETE FROM {table}")


# --------------------------------------------------------------------- mappers
def _task_from_row(row: sqlite3.Row) -> TaskRecord:
    keys = set(row.keys())
    return TaskRecord(
        task_id=row["task_id"],
        thread_id=row["thread_id"],
        trace_id=row["trace_id"],
        user_id=row["user_id"],
        case_id=row["case_id"],
        request=row["request"],
        request_preview=row["request_preview"] if "request_preview" in keys else "",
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
    keys = set(row.keys())
    return MemoryFact(
        fact_id=row["fact_id"],
        user_id=row["user_id"],
        case_id=row["scope"] or None,
        key=row["key"],
        value=row["value"],
        category=row["category"],
        confidence=float(row["confidence"]) if "confidence" in keys else 1.0,
        source_task_id=row["source_task_id"],
        expires_at=row["expires_at"] if "expires_at" in keys else None,
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _approval_from_row(row: sqlite3.Row) -> ApprovalRecord:
    keys = set(row.keys())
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
        expires_at=row["expires_at"] if "expires_at" in keys else None,
        decided_at=row["decided_at"],
        decided_by=row["decided_by"],
        decision_note=row["decision_note"],
    )


def _job_from_row(row: sqlite3.Row) -> JobRecord:
    keys = set(row.keys())
    return JobRecord(
        job_id=row["job_id"],
        idempotency_key=row["idempotency_key"],
        job_type=row["job_type"],
        payload=_json_load(row["payload"]),
        status=row["status"],
        attempts=int(row["attempts"]),
        max_attempts=int(row["max_attempts"]),
        next_run_at=row["next_run_at"],
        lease_expires_at=row["lease_expires_at"] if "lease_expires_at" in keys else None,
        worker_id=row["worker_id"] if "worker_id" in keys else None,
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
