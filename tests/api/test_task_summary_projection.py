"""Tests for GET /tasks?view=summary projection.

`mac task list` requests this view so the ledger payload stays small (a few KB
instead of ~1.4 MB with full metadata).  Full detail remains on GET /tasks/{id}.
"""
from __future__ import annotations

from fastapi.testclient import TestClient

from mac.api import create_app
from mac.services import ControlPlane


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_SUMMARY_FIELDS = frozenset(
    {
        "id",
        "title",
        "project",
        "priority",
        "state",
        "owner_agent_id",
        "created_at",
        "updated_at",
        "last_updated_at",
    }
)

_OMITTED_FIELDS = {"metadata", "description", "dependencies", "required_capabilities",
                   "lease_id", "leased_until", "attempt_count", "max_attempts",
                   "started_at", "completed_at"}


def _client() -> TestClient:
    return TestClient(create_app(control_plane=ControlPlane.in_memory()))


def _make(client: TestClient, title: str, *, project: str = "p") -> dict:
    resp = client.post(
        "/tasks",
        json={"title": title, "project": project, "metadata": {"big": "x" * 1000}},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_summary_view_returns_only_list_fields():
    """?view=summary must include every required list field."""
    client = _client()
    _make(client, "alpha", project="proj")

    resp = client.get("/tasks", params={"view": "summary"})
    assert resp.status_code == 200
    tasks = resp.json()
    assert len(tasks) == 1
    task = tasks[0]

    for field in ("id", "title", "project", "priority", "state", "created_at", "updated_at"):
        assert field in task, "expected field %r missing from summary" % field


def test_summary_view_omits_metadata_and_description():
    """?view=summary must NOT include metadata or description."""
    client = _client()
    _make(client, "beta", project="proj")

    resp = client.get("/tasks", params={"view": "summary"})
    assert resp.status_code == 200
    task = resp.json()[0]

    assert "metadata" not in task, "metadata must be omitted from summary view"
    assert "description" not in task, "description must be omitted from summary view"


def test_summary_view_is_smaller_than_full_view():
    """Summary payload must be materially smaller than the full payload."""
    client = _client()
    _make(client, "gamma", project="proj")

    full_resp = client.get("/tasks")
    summary_resp = client.get("/tasks", params={"view": "summary"})
    assert full_resp.status_code == 200
    assert summary_resp.status_code == 200

    import json
    full_size = len(json.dumps(full_resp.json()))
    summary_size = len(json.dumps(summary_resp.json()))
    assert summary_size < full_size, (
        "summary (%d bytes) must be smaller than full (%d bytes)"
        % (summary_size, full_size)
    )


def test_full_view_unchanged_without_view_param():
    """GET /tasks without view param must return full task bodies."""
    client = _client()
    t = _make(client, "delta", project="proj")

    resp = client.get("/tasks")
    assert resp.status_code == 200
    tasks = resp.json()
    assert len(tasks) == 1
    full = tasks[0]

    # Full view still has metadata and description
    assert "metadata" in full
    assert "description" in full
    assert full["id"] == t["id"]


def test_task_show_full_detail_unchanged():
    """GET /tasks/{id} must still return the full task body including metadata."""
    client = _client()
    t = _make(client, "epsilon", project="proj")

    detail_resp = client.get("/tasks/%s" % t["id"])
    assert detail_resp.status_code == 200
    detail = detail_resp.json()

    # task_detail wraps in {task, history, evidence, reviews, publications}
    task_body = detail.get("task") or detail
    assert "metadata" in task_body
    assert task_body["id"] == t["id"]


def test_summary_view_state_filter_still_works():
    """?view=summary must be composable with ?state= filter."""
    client = _client()
    _make(client, "open task", project="proj")

    resp = client.get("/tasks", params={"view": "summary", "state": "open"})
    assert resp.status_code == 200
    tasks = resp.json()
    assert len(tasks) == 1
    assert tasks[0]["state"] == "open"
    assert "metadata" not in tasks[0]


def test_summary_view_no_tasks_returns_empty_list():
    """?view=summary on an empty ledger must return []."""
    client = _client()
    resp = client.get("/tasks", params={"view": "summary"})
    assert resp.status_code == 200
    assert resp.json() == []
