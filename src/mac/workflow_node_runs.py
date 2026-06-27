"""Helper functions for the workflow_node_runs persistence layer.

Each activated workflow node within a run is tracked as a single row
keyed on (run_id, node_key).  The UNIQUE constraint on those two columns
enforces idempotent fan-out: calling create_node_run twice for the same
(run_id, node_key) raises IntegrityError / StoreError instead of silently
inserting a duplicate.

Valid ``status`` values mirror the task-state vocabulary where applicable:

    pending     -- created but no task spawned yet
    running     -- task claimed/started
    completed   -- task reached COMPLETED
    failed      -- task reached FAILED or BLOCKED
    cancelled   -- task reached CANCELLED
    skipped     -- node was bypassed (e.g. pre-decided approval)
"""

from __future__ import annotations

from typing import Any, Optional

from mac.models import NotFoundError, json_dumps, new_id, utcnow

VALID_NODE_RUN_STATUSES = frozenset(
    {"pending", "running", "completed", "failed", "cancelled", "skipped"}
)


def create_node_run(
    store: Any,
    *,
    run_id: str,
    node_key: str,
    status: str = "pending",
    task_id: Optional[str] = None,
    attempt: int = 1,
    activation_decision: Optional[str] = None,
) -> str:
    """Insert a new workflow_node_runs row and return its id.

    Raises ``sqlite3.IntegrityError`` (SQLite) or ``StoreError`` (Postgres)
    when the (run_id, node_key) pair already exists — callers that need
    idempotency should catch those errors or use ``get_node_run`` first.
    """
    now = utcnow()
    node_run_id = new_id("wnr")
    store.execute(
        """
        INSERT INTO workflow_node_runs (
            id, run_id, node_key, status, task_id, attempt,
            activation_decision, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            node_run_id,
            run_id,
            node_key,
            status,
            task_id,
            attempt,
            activation_decision,
            now,
            now,
        ),
    )
    return node_run_id


def get_node_run(store: Any, run_id: str, node_key: str) -> Any:
    """Return the workflow_node_runs row for (run_id, node_key).

    Raises ``NotFoundError`` when the row does not exist.
    """
    row = store.query_one(
        "SELECT * FROM workflow_node_runs WHERE run_id = ? AND node_key = ?",
        (run_id, node_key),
    )
    if row is None:
        raise NotFoundError(
            "workflow_node_run not found: run_id=%s node_key=%s" % (run_id, node_key)
        )
    return row


def update_node_run_status(
    store: Any,
    run_id: str,
    node_key: str,
    *,
    status: str,
    task_id: Optional[str] = None,
) -> None:
    """Update the status (and optionally task_id) of a workflow_node_runs row.

    The row must already exist; the caller is responsible for ensuring that.
    ``task_id``, when provided, overwrites the stored value.  Pass ``None``
    to leave the existing task_id unchanged (the column is set only when the
    caller explicitly supplies a value).
    """
    now = utcnow()
    if task_id is not None:
        store.execute(
            """
            UPDATE workflow_node_runs
            SET status = ?, task_id = ?, updated_at = ?
            WHERE run_id = ? AND node_key = ?
            """,
            (status, task_id, now, run_id, node_key),
        )
    else:
        store.execute(
            """
            UPDATE workflow_node_runs
            SET status = ?, updated_at = ?
            WHERE run_id = ? AND node_key = ?
            """,
            (status, now, run_id, node_key),
        )
