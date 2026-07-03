"""Tests for GET /tasks?view=summary projection.

The summary view returns only list-view fields (id, title, project, priority,
state, owner_agent_id, created_at, updated_at, last_updated_at), omitting
metadata, description, and other blobs that bloat the payload.
"""
from __future__ import annotations

from fastapi.testclient import TestClient

from mac.api import create_app
from mac.services import ControlPlane

# Fields that MUST appear in every summary row.
_REQUIRED_SUMMARY_FIELDS = {"id", "title", "project", "priority", "state", "created_at", "updated_at"}

# Fields that must NEVER appear in a summary row.
_EXCLUDED_FIELDS = {"metadata", "description", "dependencies", "required_capabilities", "lease_id",
                    "leased_until", "attempt_count", "max_attempts", "started_at", "completed_at"}


def _client() -> TestClient:
    return TestClient(create_app(control_plane=ControlPlane.in_memory()))


def _make(client: TestClient, title: str, *, project: str = "p") -> dict:
    resp = client.post("/tasks", json={"title": title, "project": project})
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_summary_view_omits_metadata_and_description():
    client = _client()
    _make(client, "task one")
    resp = client.get("/tasks", params={"view": "summary"})
    assert resp.status_code == 200
    tasks = resp.json()
    assert len(tasks) >= 1
    for task in tasks:
        for excluded in _EXCLUDED_FIELDS:
            assert excluded not in task, (
                "field %r must be absent in summary view but was present" % excluded
            )


def test_summary_view_contains_required_fields():
    client = _client()
    _make(client, "task alpha", project="proj-a")
    resp = client.get("/tasks", params={"view": "summary"})
    assert resp.status_code == 200
    tasks = resp.json()
    assert len(tasks) >= 1
    for task in tasks:
        for field in _REQUIRED_SUMMARY_FIELDS:
            assert field in task, "required field %r missing from summary row" % field


def test_full_view_still_includes_metadata_and_description():
    """GET /tasks without view= returns full task bodies (backward compat)."""
    client = _client()
    _make(client, "task full")
    resp = client.get("/tasks")
    assert resp.status_code == 200
    tasks = resp.json()
    assert len(tasks) >= 1
    for task in tasks:
        assert "metadata" in task, "full view must include metadata"
        assert "description" in task, "full view must include description"


def test_task_show_unchanged():
    """GET /tasks/{id} always returns the full task detail (unaffected)."""
    client = _client()
    task = _make(client, "show task")
    resp = client.get("/tasks/%s" % task["id"])
    assert resp.status_code == 200
    data = resp.json()
    # task_detail wraps the task under a 'task' key
    inner = data.get("task", data)
    assert inner.get("id") == task["id"]
    assert "metadata" in inner, "task show must include metadata"
    assert "description" in inner, "task show must include description"


def test_summary_view_state_filter_still_works():
    """view=summary is compatible with existing query filters like state=."""
    client = _client()
    _make(client, "open task")
    resp = client.get("/tasks", params={"view": "summary", "state": "open"})
    assert resp.status_code == 200
    tasks = resp.json()
    assert all(t.get("state") == "open" for t in tasks)
    for task in tasks:
        assert "metadata" not in task


def test_summary_view_payload_is_smaller_than_full():
    """Summary rows have fewer bytes than full rows for the same tasks."""
    import json as _json

    client = _client()
    # Create a task with some metadata to make the size difference obvious.
    cp = ControlPlane.in_memory()
    from mac.api import create_app as _ca
    from fastapi.testclient import TestClient as _TC
    client2 = _TC(_ca(control_plane=cp))
    resp = client2.post(
        "/tasks",
        json={
            "title": "fat task",
            "project": "p",
            "metadata": {"big_blob": "x" * 500},
        },
    )
    assert resp.status_code == 200

    full = client2.get("/tasks").json()
    summary = client2.get("/tasks", params={"view": "summary"}).json()
    full_size = len(_json.dumps(full))
    summary_size = len(_json.dumps(summary))
    assert summary_size < full_size, (
        "summary payload (%d bytes) should be smaller than full (%d bytes)" % (summary_size, full_size)
    )
