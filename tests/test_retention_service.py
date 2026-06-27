"""Tests for the read-only retention inventory and action-event attribute cap.

The retention service was simplified (2026-06-27) to remove all mutation,
pruning, policy, and dry-run-deletion machinery.  These tests verify:

- ``RetentionService.stats()`` accurately reports row counts, byte estimates,
  and age for each record class.
- No deletion path is reachable from ``RetentionService`` or the action-event
  service.
- The action-event attribute cap truncates oversized payloads without
  breaking normal-sized events.
- ``ControlPlane`` has no retention prune/policy/dry-run facade.
"""

from __future__ import annotations

import inspect
import json
from typing import Any, Dict, List, Optional

import pytest

from mac.action_event_service import (
    ACTION_EVENT_MAX_ATTRIBUTES_BYTES,
    ActionEventService,
    _cap_attributes,
)
from mac.models import new_id, utcnow
from mac.retention_service import (
    RECORD_CLASS_CONFIG,
    RecordClassStats,
    RetentionService,
)
from mac.services import ControlPlane
from mac.store import SQLiteStore


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def store(tmp_path):
    """Ephemeral SQLite store with fully initialised schema."""
    db_path = str(tmp_path / "test.db")
    s = SQLiteStore(db_path)
    return s


@pytest.fixture()
def cp(store):
    """ControlPlane backed by the ephemeral store."""
    return ControlPlane(store, secret_key="test-secret-key-for-retention-tests-32+")


@pytest.fixture()
def retention(store):
    """RetentionService backed by the ephemeral store."""
    return RetentionService(store)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _insert_obs(store, name: str = "test.event", level: str = "info") -> str:
    """Insert a minimal observability_events row; returns the row id."""
    obs_id = new_id("obs")
    store.execute(
        "INSERT INTO observability_events"
        " (id, kind, layer, source, level, name, value, unit, detail, created_at)"
        " VALUES (?, 'log', 'control_plane', 'test', ?, ?, NULL, '', '{}', ?)",
        (obs_id, level, name, utcnow()),
    )
    return obs_id


def _insert_action_event(store, task_id: Optional[str] = None) -> str:
    """Insert a minimal action_events row; returns event_id."""
    svc = ActionEventService(store)
    evt = svc.record_action_event(
        actor="test",
        action_type="test",
        action_name="test.action",
        task_id=task_id,
        outcome="success",
    )
    return evt.event_id


# ---------------------------------------------------------------------------
# RetentionService: record class config
# ---------------------------------------------------------------------------


class TestRecordClassConfig:
    def test_known_classes(self):
        expected = {
            "action_events",
            "command_audit",
            "evidence_artifacts",
            "observability_events",
            "operator_notifications",
        }
        assert set(RECORD_CLASS_CONFIG.keys()) == expected

    def test_each_class_has_required_keys(self):
        required = {"table", "pk", "ts", "size_col"}
        for rc, cfg in RECORD_CLASS_CONFIG.items():
            assert required <= set(cfg.keys()), (
                "record class %r missing keys" % rc
            )


# ---------------------------------------------------------------------------
# RetentionService.stats()
# ---------------------------------------------------------------------------


class TestRetentionStats:
    def test_stats_returns_all_classes_when_no_filter(self, retention):
        result = retention.stats()
        classes = {r["record_class"] for r in result}
        assert classes == set(RECORD_CLASS_CONFIG.keys())

    def test_stats_filters_by_class(self, retention):
        result = retention.stats("observability_events")
        assert len(result) == 1
        assert result[0]["record_class"] == "observability_events"

    def test_stats_zero_rows_initially(self, retention):
        for item in retention.stats():
            assert item["row_count"] == 0
            assert item["estimated_bytes"] == 0
            assert item["oldest_ts"] is None
            assert item["newest_ts"] is None

    def test_stats_counts_rows_after_insert(self, store, retention):
        _insert_obs(store, name="test.count")
        result = retention.stats("observability_events")
        assert result[0]["row_count"] == 1

    def test_stats_unknown_class_raises(self, retention):
        from mac.models import ValidationError
        with pytest.raises(ValidationError):
            retention.stats("does_not_exist")

    def test_stats_includes_oldest_newest(self, store, retention):
        _insert_obs(store, name="first")
        _insert_obs(store, name="second")
        result = retention.stats("observability_events")
        assert result[0]["oldest_ts"] is not None
        assert result[0]["newest_ts"] is not None

    def test_stats_dict_has_required_fields(self, retention):
        result = retention.stats()
        required = {
            "record_class",
            "row_count",
            "estimated_bytes",
            "estimated_mb",
            "oldest_ts",
            "newest_ts",
            "rows_last_hour",
            "rows_last_day",
            "projected_daily_rows",
        }
        for item in result:
            assert required <= set(item.keys()), (
                "stats dict missing keys for %r" % item["record_class"]
            )

    def test_stats_action_events_counted(self, store, retention):
        _insert_action_event(store)
        result = retention.stats("action_events")
        assert result[0]["row_count"] == 1


# ---------------------------------------------------------------------------
# No deletion path reachable — structural assertions
# ---------------------------------------------------------------------------


class TestNoDeletionPath:
    """Verify that no deletion or mutation entry point exists on RetentionService
    or ControlPlane (retention section).
    """

    FORBIDDEN_NAMES = {
        "prune",
        "prune_all",
        "dry_run",
        "delete",
        "set_policy",
        "get_policy",
        "list_policies",
        "_execute_prune",
        "_apply_exclusions",
        "_emit_audit",
        "_retention_obs_recorder",
    }

    def test_retention_service_has_no_mutation_methods(self):
        svc_names = {
            name
            for name, _ in inspect.getmembers(RetentionService, predicate=inspect.isfunction)
        }
        found = self.FORBIDDEN_NAMES & svc_names
        assert not found, (
            "RetentionService still has mutation/deletion methods: %r" % found
        )

    def test_control_plane_has_no_retention_prune(self, cp):
        for name in ("retention_prune", "retention_prune_all", "retention_dry_run",
                     "retention_list_policies", "retention_set_policy"):
            assert not hasattr(cp, name), (
                "ControlPlane still exposes forbidden retention method: %r" % name
            )

    def test_retention_service_has_no_deletion_attribute(self):
        """RetentionService must not hold a _policies dict (in-memory policy store)."""
        svc = RetentionService.__new__(RetentionService)
        # Only check class-level attributes; instance attributes require __init__
        class_attrs = set(vars(RetentionService).keys())
        assert "_policies" not in class_attrs

    def test_retention_policy_class_absent(self):
        import mac.retention_service as rs
        assert not hasattr(rs, "RetentionPolicy"), (
            "RetentionPolicy (policy machinery) still present in retention_service"
        )

    def test_prune_report_class_absent(self):
        import mac.retention_service as rs
        assert not hasattr(rs, "PruneReport"), (
            "PruneReport still present in retention_service"
        )

    def test_no_delete_sql_in_retention_service(self):
        """Verify no DELETE statement appears anywhere in retention_service.py."""
        import mac.retention_service as rs
        import importlib, pathlib
        src = pathlib.Path(rs.__file__).read_text()
        # strip comments
        lines = [l for l in src.splitlines() if not l.strip().startswith("#")]
        combined = " ".join(lines).upper()
        assert "DELETE FROM" not in combined, (
            "retention_service.py contains a DELETE statement"
        )

    def test_control_plane_has_no_self_retention(self, store):
        """ControlPlane.__init__ must not assign self.retention."""
        cp = ControlPlane(store, secret_key="test-secret-key-for-retention-tests-32+")
        assert not hasattr(cp, "retention"), (
            "ControlPlane still creates self.retention (RetentionService instance)"
        )


# ---------------------------------------------------------------------------
# Action-event attribute cap (retained: read-only guard, not a deletion path)
# ---------------------------------------------------------------------------


class TestActionEventAttributeCap:
    def test_small_attributes_pass_through(self):
        attrs = {"key": "value", "number": 42}
        result = _cap_attributes(attrs)
        assert result == attrs

    def test_oversized_attributes_are_truncated(self):
        big = {"data": "x" * (ACTION_EVENT_MAX_ATTRIBUTES_BYTES + 1000)}
        result = _cap_attributes(big)
        assert result.get("_truncated") is True
        assert "_keys" in result
        assert "_max_bytes" in result
        assert "_original_bytes" in result

    def test_cap_preserves_top_level_keys(self):
        big = {
            "field_a": "x" * (ACTION_EVENT_MAX_ATTRIBUTES_BYTES + 1000),
            "field_b": "hello",
        }
        result = _cap_attributes(big)
        assert "field_a" in result["_keys"] or "field_b" in result["_keys"]

    def test_action_event_service_caps_on_write(self, store):
        svc = ActionEventService(store)
        big_attrs = {"payload": "z" * (ACTION_EVENT_MAX_ATTRIBUTES_BYTES + 5000)}
        evt = svc.record_action_event(
            actor="test",
            action_type="test",
            action_name="test.cap",
            outcome="success",
            attributes=big_attrs,
        )
        row = store.query_one(
            "SELECT attributes FROM action_events WHERE event_id = ?",
            (evt.event_id,),
        )
        stored_attrs = json.loads(row["attributes"]) if isinstance(row["attributes"], str) else row["attributes"]
        assert stored_attrs.get("_truncated") is True

    def test_normal_action_event_attributes_not_truncated(self, store):
        svc = ActionEventService(store)
        normal_attrs = {"status": "ok", "count": 1}
        evt = svc.record_action_event(
            actor="test",
            action_type="test",
            action_name="test.normal",
            outcome="success",
            attributes=normal_attrs,
        )
        row = store.query_one(
            "SELECT attributes FROM action_events WHERE event_id = ?",
            (evt.event_id,),
        )
        stored_attrs = json.loads(row["attributes"]) if isinstance(row["attributes"], str) else row["attributes"]
        assert "_truncated" not in stored_attrs

    def test_action_event_cap_constant_matches_obs_cap(self):
        """The action-event cap should equal ObservabilityService.MAX_DETAIL_BYTES."""
        from mac.observability_service import ObservabilityService
        assert ACTION_EVENT_MAX_ATTRIBUTES_BYTES == ObservabilityService.MAX_DETAIL_BYTES
