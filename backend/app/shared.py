"""Optional PostgreSQL ledger for multi-instance approvals and idempotency.

SQLite remains the zero-config store. When ``SHARED_DATABASE_URL`` is set, two
small pieces of state are mirrored to Postgres so they survive a serverless cold
start and are visible from every instance:

* pending approvals, including the signed recovery token, so any console can
  list them and a fresh instance can replay the decision;
* completed idempotent task results plus a short claim, so a retry with the same
  ``Idempotency-Key`` does not execute the workflow (and a refund) twice.

This is deliberately not a full task/checkpoint database: the business record
and LangGraph checkpoints stay local. The approval token is what lets a fresh
instance rebuild a paused workflow.
"""

from __future__ import annotations

import json
import threading
from typing import Any

from .observability import get_logger
from .schemas import ApprovalRecord, ApprovalStatus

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
"""


class SharedStore:
    """Best-effort Postgres mirror. Failures never break the local workflow."""

    def __init__(self, url: str, *, timeout: float = 5.0):
        self.url = url
        self.timeout = timeout
        self._schema_ready = False
        self._schema_lock = threading.Lock()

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
        for row in rows:
            try:
                record = ApprovalRecord.model_validate(row["payload"])
                if record.status is ApprovalStatus.PENDING:
                    approvals.append(record)
            except Exception:  # noqa: BLE001 - ignore a malformed old row
                continue
        return approvals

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
