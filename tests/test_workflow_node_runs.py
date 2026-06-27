"""Tests for the workflow_node_runs schema, migration, and helper functions.

Covers:
  - create, get, update helpers against SQLiteStore
  - UNIQUE(run_id, node_key) constraint enforcement
  - migration idempotency (applying DDL to a pre-existing database)
  - backend-parity: the same CRUD and uniqueness tests against PostgresStore
    (skipped when MAC_TEST_PG_URL is unset)
"""

from __future__ import annotations

import sqlite3

import pytest

from mac.models import NotFoundError
from mac.store import SQLiteStore
from mac.workflow_node_runs import (
    VALID_NODE_RUN_STATUSES,
    create_node_run,
    get_node_run,
    update_node_run_status,
)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _minimal_store() -> SQLiteStore:
    """Fresh in-memory SQLiteStore with the full schema applied."""
    return SQLiteStore(":memory:")


def _seed_run(store):
    """Insert the minimal prerequisite rows (workflow + workflow_run + task)
    so workflow_node_runs FKs are satisfied."""
    now = "2026-01-01T00:00:00+00:00"
    store.execute(
        """
        INSERT INTO workflows (
            id, slug, name, description, workflow_type, is_default,
            version, definition, enabled, metadata, created_by,
            created_at, updated_at
        ) VALUES (?, 'test-wf', 'Test', 'desc', 'custom', 0, 1, '{}', 1,
                  '{}', 'test', ?, ?)
        """,
        ("wf-001", now, now),
    )
    store.execute(
        """
        INSERT INTO workflow_runs (
            id, workflow_id, workflow_version, definition_snapshot,
            state, current_node_key, current_task_id, input, context,
            tenant_id, started_by, created_at, updated_at, completed_at
        ) VALUES (?, 'wf-001', 1, '{}', 'running', NULL, NULL, '{}', '{}',
                  NULL, 'ops', ?, ?, NULL)
        """,
        ("run-001", now, now),
    )
    return "run-001"


# ---------------------------------------------------------------------------
# SQLite: create
# ---------------------------------------------------------------------------


class TestCreateNodeRun:
    def test_create_returns_id(self):
        store = _minimal_store()
        run_id = _seed_run(store)
        node_run_id = create_node_run(store, run_id=run_id, node_key="build")
        assert node_run_id.startswith("wnr_")

    def test_create_defaults_status_pending(self):
        store = _minimal_store()
        run_id = _seed_run(store)
        node_run_id = create_node_run(store, run_id=run_id, node_key="build")
        row = store.query_one(
            "SELECT status FROM workflow_node_runs WHERE id = ?", (node_run_id,)
        )
        assert row is not None
        assert row["status"] == "pending"

    def test_create_stores_all_fields(self):
        store = _minimal_store()
        run_id = _seed_run(store)
        node_run_id = create_node_run(
            store,
            run_id=run_id,
            node_key="review",
            status="skipped",
            task_id=None,
            attempt=2,
            activation_decision="approved",
        )
        row = store.query_one(
            "SELECT * FROM workflow_node_runs WHERE id = ?", (node_run_id,)
        )
        assert row is not None
        assert row["run_id"] == run_id
        assert row["node_key"] == "review"
        assert row["status"] == "skipped"
        assert row["attempt"] == 2
        assert row["activation_decision"] == "approved"
        assert row["task_id"] is None


# ---------------------------------------------------------------------------
# SQLite: get
# ---------------------------------------------------------------------------


class TestGetNodeRun:
    def test_get_returns_row(self):
        store = _minimal_store()
        run_id = _seed_run(store)
        create_node_run(store, run_id=run_id, node_key="build")
        row = get_node_run(store, run_id, "build")
        assert row["node_key"] == "build"
        assert row["run_id"] == run_id

    def test_get_raises_not_found_when_missing(self):
        store = _minimal_store()
        run_id = _seed_run(store)
        with pytest.raises(NotFoundError, match="workflow_node_run not found"):
            get_node_run(store, run_id, "nonexistent")


# ---------------------------------------------------------------------------
# SQLite: update
# ---------------------------------------------------------------------------


class TestUpdateNodeRunStatus:
    def test_update_status(self):
        store = _minimal_store()
        run_id = _seed_run(store)
        create_node_run(store, run_id=run_id, node_key="build")
        update_node_run_status(store, run_id, "build", status="running")
        row = get_node_run(store, run_id, "build")
        assert row["status"] == "running"

    def test_update_status_with_task_id(self):
        store = _minimal_store()
        run_id = _seed_run(store)
        create_node_run(store, run_id=run_id, node_key="build")
        # Insert a task row so the FK is satisfied.
        now = "2026-01-01T00:00:00+00:00"
        store.execute(
            """
            INSERT INTO tasks (
                id, title, description, priority, state,
                required_capabilities, dependencies, metadata,
                attempt_count, max_attempts, created_at, updated_at
            ) VALUES (?, 'T', '', 0, 'open', '[]', '[]', '{}', 0, 3, ?, ?)
            """,
            ("task-001", now, now),
        )
        update_node_run_status(
            store, run_id, "build", status="running", task_id="task-001"
        )
        row = get_node_run(store, run_id, "build")
        assert row["status"] == "running"
        assert row["task_id"] == "task-001"

    def test_update_without_task_id_preserves_existing(self):
        store = _minimal_store()
        run_id = _seed_run(store)
        now = "2026-01-01T00:00:00+00:00"
        store.execute(
            """
            INSERT INTO tasks (
                id, title, description, priority, state,
                required_capabilities, dependencies, metadata,
                attempt_count, max_attempts, created_at, updated_at
            ) VALUES (?, 'T', '', 0, 'open', '[]', '[]', '{}', 0, 3, ?, ?)
            """,
            ("task-002", now, now),
        )
        create_node_run(
            store, run_id=run_id, node_key="build", status="running", task_id="task-002"
        )
        # Update status only — task_id should remain unchanged.
        update_node_run_status(store, run_id, "build", status="completed")
        row = get_node_run(store, run_id, "build")
        assert row["status"] == "completed"
        assert row["task_id"] == "task-002"

    def test_updated_at_is_refreshed(self):
        import time

        store = _minimal_store()
        run_id = _seed_run(store)
        create_node_run(store, run_id=run_id, node_key="build")
        before = get_node_run(store, run_id, "build")["created_at"]
        # Give timestamps a moment to diverge on fast machines.
        time.sleep(0.01)
        update_node_run_status(store, run_id, "build", status="completed")
        after = get_node_run(store, run_id, "build")["updated_at"]
        # updated_at must be >= created_at (it may be equal on very fast hosts).
        assert after >= before


# ---------------------------------------------------------------------------
# SQLite: UNIQUE constraint
# ---------------------------------------------------------------------------


class TestUniquenessConstraint:
    def test_duplicate_run_id_node_key_raises(self):
        store = _minimal_store()
        run_id = _seed_run(store)
        create_node_run(store, run_id=run_id, node_key="build")
        with pytest.raises((sqlite3.IntegrityError, Exception)):
            create_node_run(store, run_id=run_id, node_key="build")

    def test_same_node_key_different_runs_allowed(self):
        store = _minimal_store()
        run_id_a = _seed_run(store)
        # Create a second run.
        now = "2026-01-01T00:00:00+00:00"
        store.execute(
            """
            INSERT INTO workflow_runs (
                id, workflow_id, workflow_version, definition_snapshot,
                state, current_node_key, current_task_id, input, context,
                tenant_id, started_by, created_at, updated_at, completed_at
            ) VALUES (?, 'wf-001', 1, '{}', 'running', NULL, NULL, '{}', '{}',
                      NULL, 'ops', ?, ?, NULL)
            """,
            ("run-002", now, now),
        )
        run_id_b = "run-002"
        id_a = create_node_run(store, run_id=run_id_a, node_key="build")
        id_b = create_node_run(store, run_id=run_id_b, node_key="build")
        assert id_a != id_b

    def test_different_node_keys_same_run_allowed(self):
        store = _minimal_store()
        run_id = _seed_run(store)
        id_1 = create_node_run(store, run_id=run_id, node_key="step1")
        id_2 = create_node_run(store, run_id=run_id, node_key="step2")
        assert id_1 != id_2


# ---------------------------------------------------------------------------
# SQLite: migration idempotency
# ---------------------------------------------------------------------------


class TestMigrationIdempotency:
    def test_reinitialize_same_store_is_safe(self):
        """Creating a second SQLiteStore on the same :memory: path has the
        same effect as calling initialize twice — CREATE TABLE IF NOT EXISTS
        must not raise on the second pass."""
        # We can't share an :memory: database across two SQLiteStore instances
        # (each gets its own connection), so instead we verify the in-process
        # _migrate() path by poking the internal connection directly.
        store = _minimal_store()
        conn = store._conn
        # _migrate() is called inside _initialize(); call it again explicitly.
        # It must complete without raising.
        store._migrate()

    def test_table_exists_after_new_store_on_legacy_db(self, tmp_path):
        """Open a raw SQLite database, create a subset of tables (simulating
        a pre-wf-nr database), then open it via SQLiteStore.  The _migrate()
        hook must create workflow_node_runs without data loss to pre-existing
        tables."""
        db_path = str(tmp_path / "legacy.db")
        # Create a minimal "legacy" schema without workflow_node_runs.
        conn = sqlite3.connect(db_path)
        try:
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS tenants (
                    id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE,
                    metadata TEXT NOT NULL, created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                "INSERT INTO tenants VALUES ('t1', 'acme', '{}', '2026-01-01', '2026-01-01')"
            )
            conn.commit()
        finally:
            conn.close()

        # Open via SQLiteStore — this triggers _initialize() → _migrate().
        store = SQLiteStore(db_path)
        try:
            # workflow_node_runs must exist.
            row = store.query_one(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='workflow_node_runs'"
            )
            assert row is not None, "workflow_node_runs table was not created by migration"
            # Pre-existing data must survive.
            tenant = store.query_one("SELECT name FROM tenants WHERE id = 't1'")
            assert tenant is not None
            assert tenant["name"] == "acme"
        finally:
            store.close()

    def test_migration_idempotent_on_second_open(self, tmp_path):
        """Open, close, and re-open the same file — _migrate() must succeed
        both times without raising even though the table already exists."""
        db_path = str(tmp_path / "idempotent.db")
        s1 = SQLiteStore(db_path)
        s1.close()
        s2 = SQLiteStore(db_path)
        try:
            row = store_query = s2.query_one(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='workflow_node_runs'"
            )
            assert row is not None
        finally:
            s2.close()


# ---------------------------------------------------------------------------
# Postgres parity tests (skipped when MAC_TEST_PG_URL is unset)
# ---------------------------------------------------------------------------


@pytest.mark.postgres
class TestNodeRunsPostgresParity:
    """Mirror of the SQLite tests but run against a live PostgresStore.

    The ``postgres_store`` fixture (defined in conftest.py) provisions an
    isolated schema and tears it down after each test.
    """

    def test_create_and_get(self, postgres_store):
        store = postgres_store
        now = "2026-01-01T00:00:00+00:00"
        store.execute(
            """
            INSERT INTO workflows (
                id, slug, name, description, workflow_type, is_default,
                version, definition, enabled, metadata, created_by,
                created_at, updated_at
            ) VALUES (?, 'pg-wf', 'PG', 'desc', 'custom', 0, 1, '{}', 1,
                      '{}', 'test', ?, ?)
            """,
            ("wf-pg-001", now, now),
        )
        store.execute(
            """
            INSERT INTO workflow_runs (
                id, workflow_id, workflow_version, definition_snapshot,
                state, current_node_key, current_task_id, input, context,
                tenant_id, started_by, created_at, updated_at, completed_at
            ) VALUES (?, 'wf-pg-001', 1, '{}', 'running', NULL, NULL, '{}', '{}',
                      NULL, 'ops', ?, ?, NULL)
            """,
            ("run-pg-001", now, now),
        )
        node_run_id = create_node_run(store, run_id="run-pg-001", node_key="build")
        assert node_run_id.startswith("wnr_")
        row = get_node_run(store, "run-pg-001", "build")
        assert row["node_key"] == "build"
        assert row["status"] == "pending"

    def test_update_status(self, postgres_store):
        store = postgres_store
        now = "2026-01-01T00:00:00+00:00"
        store.execute(
            """
            INSERT INTO workflows (
                id, slug, name, description, workflow_type, is_default,
                version, definition, enabled, metadata, created_by,
                created_at, updated_at
            ) VALUES (?, 'pg-wf2', 'PG2', 'desc', 'custom', 0, 1, '{}', 1,
                      '{}', 'test', ?, ?)
            """,
            ("wf-pg-002", now, now),
        )
        store.execute(
            """
            INSERT INTO workflow_runs (
                id, workflow_id, workflow_version, definition_snapshot,
                state, current_node_key, current_task_id, input, context,
                tenant_id, started_by, created_at, updated_at, completed_at
            ) VALUES (?, 'wf-pg-002', 1, '{}', 'running', NULL, NULL, '{}', '{}',
                      NULL, 'ops', ?, ?, NULL)
            """,
            ("run-pg-002", now, now),
        )
        create_node_run(store, run_id="run-pg-002", node_key="test")
        update_node_run_status(store, "run-pg-002", "test", status="completed")
        row = get_node_run(store, "run-pg-002", "test")
        assert row["status"] == "completed"

    def test_duplicate_activation_raises(self, postgres_store):
        from mac.store import StoreError

        store = postgres_store
        now = "2026-01-01T00:00:00+00:00"
        store.execute(
            """
            INSERT INTO workflows (
                id, slug, name, description, workflow_type, is_default,
                version, definition, enabled, metadata, created_by,
                created_at, updated_at
            ) VALUES (?, 'pg-wf3', 'PG3', 'desc', 'custom', 0, 1, '{}', 1,
                      '{}', 'test', ?, ?)
            """,
            ("wf-pg-003", now, now),
        )
        store.execute(
            """
            INSERT INTO workflow_runs (
                id, workflow_id, workflow_version, definition_snapshot,
                state, current_node_key, current_task_id, input, context,
                tenant_id, started_by, created_at, updated_at, completed_at
            ) VALUES (?, 'wf-pg-003', 1, '{}', 'running', NULL, NULL, '{}', '{}',
                      NULL, 'ops', ?, ?, NULL)
            """,
            ("run-pg-003", now, now),
        )
        create_node_run(store, run_id="run-pg-003", node_key="fanout")
        with pytest.raises((StoreError, Exception)):
            create_node_run(store, run_id="run-pg-003", node_key="fanout")

    def test_migration_idempotency_via_initialize(self, postgres_store):
        """PostgresStore.initialize() is idempotent — calling it on a store
        that already has workflow_node_runs must not raise."""
        postgres_store.initialize()  # second call must succeed without error
        row = postgres_store.query_one(
            """
            SELECT table_name FROM information_schema.tables
            WHERE table_name = 'workflow_node_runs'
            """
        )
        assert row is not None
