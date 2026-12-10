"""Optional PostgreSQL ledger for multi-instance approvals and idempotency.

SQLite remains the zero-config store. When ``SHARED_DATABASE_URL`` is set, a
few small pieces of state are mirrored to Postgres so they survive a serverless
cold start and are visible from every instance:

* pending approvals, including the signed recovery token, so any console can
  list them and a fresh instance can replay the decision;
* completed idempotent task results plus a short claim, so a retry with the same
  ``Idempotency-Key`` does not execute the workflow (and a refund) twice;
* a read-only task snapshot, so a task created on a gone instance can still be
  listed and opened instead of returning 404.

This is deliberately not a full task/checkpoint database: the authoritative
business record and LangGraph checkpoints stay local, and the snapshot is a
display/recovery copy of the task plus its events. The approval token is what
lets a fresh instance rebuild a paused workflow.
"""

from __future__ import annotations

import json
import threading
import time
from typing import Any

from .observability import get_logger
from .schemas import ApprovalRecord, ApprovalStatus, TaskView
from .utils import is_past

logger = get_logger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS shared_approvals (
    approval_id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    status TEXT NOT NULL,
    payload JSONB NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_shared_approvals_pending
    ON shared_approvals (status, user_id, updated_at DESC);

CREATE TABLE IF NOT EXISTS shared_idempotency (
    user_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    task_id TEXT NOT NULL,
    state TEXT NOT NULL,
    payload JSONB,
    claimed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, idempotency_key)
);

CREATE TABLE IF NOT EXISTS shared_tasks (
    task_id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    status TEXT NOT NULL,
    payload JSONB NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_shared_tasks_user
    ON shared_tasks (user_id, updated_at DESC);

CREATE TABLE IF NOT EXISTS shared_rate_limits (
    bucket TEXT NOT NULL,
    window_start TIMESTAMPTZ NOT NULL,
    hits INTEGER NOT NULL,
    PRIMARY KEY (bucket, window_start)
);
"""

# Snapshots are a recovery copy, not an audit archive. Keeping a bounded window
# stops a long-lived ledger from growing without limit.
SNAPSHOT_RETENTION_DAYS = 30


class SharedStore:
    """Best-effort Postgres mirror. Failures never break the local workflow."""

    def __init__(self, url: str, *, timeout: float = 5.0):
        self.url = url
        self.timeout = timeout
        self._schema_ready = False
        self._schema_lock = threading.Lock()
        self._pruned_at = 0.0
        self._rate_pruned_at = 0.0

    def _connect(self):  # type: ignore[no-untyped-def]
        import psycopg
        from psycopg.rows import dict_row

        conn = psycopg.connect(
            self.url,
            connect_timeout=max(1, int(self.timeout)),
            autocommit=True,
            row_factory=dict_row,
        )
        if not self._schema_ready:
            with self._schema_lock:
                if not self._schema_ready:
                    for statement in SCHEMA.split(";"):
                        if statement.strip():
                            conn.execute(statement)
                    self._schema_ready = True
        return conn

    def mirror_approval(self, approval: ApprovalRecord) -> None:
        payload = json.dumps(approval.model_dump(mode="json"), default=str)
        try:
            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT INTO shared_approvals (approval_id, user_id, status, payload, updated_at)
                    VALUES (%s, %s, %s, %s::jsonb, now())
                    ON CONFLICT (approval_id) DO UPDATE
                    SET user_id=excluded.user_id, status=excluded.status,
                        payload=excluded.payload, updated_at=now()
                    """,
                    (approval.approval_id, approval.user_id, approval.status.value, payload),
                )
        except Exception as exc:  # noqa: BLE001 - optional infrastructure
            logger.warning("Shared approval mirror failed: %s", exc)

    def mark_decided(self, approval_id: str, status: ApprovalStatus) -> None:
        try:
            with self._connect() as conn:
                conn.execute(
                    "UPDATE shared_approvals SET status=%s, updated_at=now()"
                    " WHERE approval_id=%s",
                    (status.value, approval_id),
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Shared approval update failed: %s", exc)

    def decided_ids(self, approval_ids: list[str]) -> set[str]:
        """Ids among these that another instance has already decided."""
        if not approval_ids:
            return set()
        try:
            with self._connect() as conn:
                rows = conn.execute(
                    "SELECT approval_id FROM shared_approvals"
                    " WHERE approval_id = ANY(%s) AND status <> 'pending'",
                    (approval_ids,),
                ).fetchall()
        except Exception as exc:  # noqa: BLE001
            logger.warning("Shared approval status read failed: %s", exc)
            return set()
        return {str(row["approval_id"]) for row in rows}

    def pending_approvals(self, user_id: str | None = None) -> list[ApprovalRecord]:
        try:
            with self._connect() as conn:
                if user_id:
                    rows = conn.execute(
                        "SELECT payload FROM shared_approvals"
                        " WHERE status='pending' AND user_id=%s"
                        " ORDER BY updated_at DESC LIMIT 100",
                        (user_id,),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT payload FROM shared_approvals"
                        " WHERE status='pending' ORDER BY updated_at DESC LIMIT 100"
                    ).fetchall()
        except Exception as exc:  # noqa: BLE001
            logger.warning("Shared approval read failed: %s", exc)
            return []
        approvals: list[ApprovalRecord] = []
        expired: list[str] = []
        for row in rows:
            try:
                record = ApprovalRecord.model_validate(row["payload"])
            except Exception:  # noqa: BLE001 - ignore a malformed old row
                continue
            if record.status is not ApprovalStatus.PENDING:
                continue
            # Nothing runs the admin reconcile loop on a serverless host, so an
            # overdue approval would otherwise stay actionable forever and fail
            # only when a reviewer clicks it. Close it here and in the ledger.
            if is_past(record.expires_at):
                expired.append(record.approval_id)
                continue
            approvals.append(record)
        if expired:
            self.mark_decided_many(expired, ApprovalStatus.REJECTED)
        return approvals

    def mark_decided_many(
        self, approval_ids: list[str], status: ApprovalStatus
    ) -> None:
        if not approval_ids:
            return
        try:
            with self._connect() as conn:
                conn.execute(
                    "UPDATE shared_approvals SET status=%s, updated_at=now()"
                    " WHERE approval_id = ANY(%s) AND status='pending'",
                    (status.value, approval_ids),
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Shared approval bulk update failed: %s", exc)

    def mirror_task(
        self, view: TaskView, events: list[dict[str, Any]] | None = None
    ) -> None:
        """Keep a display copy of the task so another instance can serve it.

        The payload also carries the execution events, because they live in
        local SQLite and would otherwise disappear with the instance. Version 2
        is a wrapper; a versionless payload is an older bare task snapshot.
        """
        payload = json.dumps(
            {
                "v": 2,
                "task": view.model_dump(mode="json"),
                "events": events or [],
            },
            default=str,
        )
        try:
            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT INTO shared_tasks (task_id, user_id, status, payload, updated_at)
                    VALUES (%s, %s, %s, %s::jsonb, now())
                    ON CONFLICT (task_id) DO UPDATE
                    SET user_id=excluded.user_id, status=excluded.status,
                        payload=excluded.payload, updated_at=now()
                    """,
                    (view.task_id, view.user_id, view.status.value, payload),
                )
                if time.monotonic() - self._pruned_at > 3600:
                    conn.execute(
                        "DELETE FROM shared_tasks WHERE updated_at < now()"
                        " - make_interval(days => %s)",
                        (SNAPSHOT_RETENTION_DAYS,),
                    )
                    self._pruned_at = time.monotonic()
        except Exception as exc:  # noqa: BLE001 - optional infrastructure
            logger.warning("Shared task mirror failed: %s", exc)

    @staticmethod
    def _parse_snapshot(payload: Any) -> dict[str, Any] | None:
        if not isinstance(payload, dict):
            return None
        if payload.get("v") == 2 and isinstance(payload.get("task"), dict):
            task_payload = payload["task"]
            events = payload.get("events")
            if not isinstance(events, list):
                events = []
        else:
            # Snapshot written before the wrapper existed: the payload is the
            # task itself and no events were stored.
            task_payload = payload
            events = []
        try:
            return {"task": TaskView.model_validate(task_payload), "events": events}
        except Exception:  # noqa: BLE001 - ignore a malformed snapshot
            return None

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        """Return ``{"task": TaskView, "events": [...]}`` for a snapshot."""
        try:
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT payload FROM shared_tasks WHERE task_id=%s", (task_id,)
                ).fetchone()
        except Exception as exc:  # noqa: BLE001
            logger.warning("Shared task read failed: %s", exc)
            return None
        if row is None:
            return None
        return self._parse_snapshot(row["payload"])

    def list_tasks(
        self,
        *,
        limit: int,
        offset: int,
        user_id: str | None = None,
        status: str | None = None,
    ) -> list[TaskView]:
        clauses = ["TRUE"]
        params: list[Any] = []
        if user_id:
            clauses.append("user_id=%s")
            params.append(user_id)
        if status:
            clauses.append("status=%s")
            params.append(status)
        params.extend([max(1, limit), max(0, offset)])
        try:
            with self._connect() as conn:
                rows = conn.execute(
                    "SELECT payload FROM shared_tasks"
                    f" WHERE {' AND '.join(clauses)}"
                    " ORDER BY updated_at DESC LIMIT %s OFFSET %s",
                    params,
                ).fetchall()
        except Exception as exc:  # noqa: BLE001
            logger.warning("Shared task list failed: %s", exc)
            return []
        tasks: list[TaskView] = []
        for row in rows:
            snapshot = self._parse_snapshot(row["payload"])
            if snapshot is not None:
                tasks.append(snapshot["task"])
        return tasks

    def hit_rate_limit(self, bucket: str, *, limit: int) -> bool | None:
        """Count one request in the current minute.

        Returns ``True`` when the caller is over the shared budget, ``False``
        when allowed, and ``None`` when Postgres cannot be reached so the caller
        can fall back to its in-process bucket.
        """
        if limit <= 0:
            return False
        try:
            with self._connect() as conn:
                row = conn.execute(
                    """
                    INSERT INTO shared_rate_limits (bucket, window_start, hits)
                    VALUES (%s, date_trunc('minute', now()), 1)
                    ON CONFLICT (bucket, window_start) DO UPDATE
                    SET hits = shared_rate_limits.hits + 1
                    RETURNING hits
                    """,
                    (bucket,),
                ).fetchone()
                if time.monotonic() - self._rate_pruned_at > 3600:
                    conn.execute(
                        "DELETE FROM shared_rate_limits"
                        " WHERE window_start < now() - interval '5 minutes'"
                    )
                    self._rate_pruned_at = time.monotonic()
        except Exception as exc:  # noqa: BLE001 - fall back to the local bucket
            logger.warning("Shared rate-limit update failed: %s", exc)
            return None
        return int(row["hits"]) > limit

    def delete_task(self, task_id: str) -> None:
        try:
            with self._connect() as conn:
                conn.execute("DELETE FROM shared_tasks WHERE task_id=%s", (task_id,))
        except Exception as exc:  # noqa: BLE001
            logger.warning("Shared task delete failed: %s", exc)

    def purge_user(self, user_id: str) -> None:
        try:
            with self._connect() as conn:
                conn.execute("DELETE FROM shared_tasks WHERE user_id=%s", (user_id,))
                # Erasure must also cover the recovery/retry mirrors, otherwise
                # a later retry on a sibling instance can revive a task whose
                # local rows were just deleted.
                conn.execute(
                    "DELETE FROM shared_approvals WHERE user_id=%s", (user_id,)
                )
                conn.execute(
                    "DELETE FROM shared_idempotency WHERE user_id=%s", (user_id,)
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Shared user purge failed: %s", exc)

    def claim_idempotency(
        self,
        *,
        user_id: str,
        key: str,
        task_id: str,
        stale_seconds: int,
    ) -> dict[str, Any] | None:
        """Claim a key, or return the completed result, or report it is busy.

        Returns ``None`` when the shared store cannot be reached, in which case
        the caller keeps the normal local-only behaviour.
        """
        try:
            with self._connect() as conn:
                inserted = conn.execute(
                    """
                    INSERT INTO shared_idempotency
                        (user_id, idempotency_key, task_id, state, payload, claimed_at)
                    VALUES (%s, %s, %s, 'running', NULL, now())
                    ON CONFLICT (user_id, idempotency_key) DO NOTHING
                    RETURNING task_id
                    """,
                    (user_id, key, task_id),
                ).fetchone()
                if inserted:
                    return {"state": "claimed", "task_id": task_id, "payload": None}
                row = conn.execute(
                    "SELECT task_id, state, payload FROM shared_idempotency"
                    " WHERE user_id=%s AND idempotency_key=%s",
                    (user_id, key),
                ).fetchone()
                if row is None:
                    return {"state": "claimed", "task_id": task_id, "payload": None}
                if row["state"] == "complete" and row["payload"] is not None:
                    return {
                        "state": "complete",
                        "task_id": row["task_id"],
                        "payload": row["payload"],
                    }
                # A crashed claim must not block this key forever.
                takeover = conn.execute(
                    """
                    UPDATE shared_idempotency
                    SET task_id=%s, state='running', payload=NULL,
                        claimed_at=now()
                    WHERE user_id=%s AND idempotency_key=%s AND state='running'
                      AND claimed_at < now() - make_interval(secs => %s)
                    RETURNING task_id
                    """,
                    (task_id, user_id, key, max(1, stale_seconds)),
                ).fetchone()
                if takeover:
                    return {"state": "claimed", "task_id": task_id, "payload": None}
                return {"state": "busy", "task_id": row["task_id"], "payload": None}
        except Exception as exc:  # noqa: BLE001
            logger.warning("Shared idempotency claim failed: %s", exc)
            return None

    def complete_idempotency(
        self,
        *,
        user_id: str,
        key: str,
        task_id: str,
        payload: dict[str, Any],
    ) -> None:
        try:
            with self._connect() as conn:
                conn.execute(
                    """
                    UPDATE shared_idempotency
                    SET state='complete', payload=%s::jsonb, claimed_at=now()
                    WHERE user_id=%s AND idempotency_key=%s AND task_id=%s
                    """,
                    (json.dumps(payload, default=str), user_id, key, task_id),
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Shared idempotency completion failed: %s", exc)


def build_shared_store(url: str, *, timeout: float = 5.0) -> SharedStore | None:
    if not url.strip():
        return None
    try:
        import psycopg  # noqa: F401
    except ImportError as exc:  # pragma: no cover - configuration error
        raise RuntimeError(
            "SHARED_DATABASE_URL is set but psycopg is not installed. "
            'Install the shared extra: pip install -e ".[shared]"'
        ) from exc
    return SharedStore(url.strip(), timeout=timeout)
