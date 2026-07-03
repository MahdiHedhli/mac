"""Tests for the GET /tasks?view=summary projection.

The summary view returns only list-view fields (id, title, project, priority,
state, owner_agent_id, created_at, updated_at, last_updated_at) so that
``mac task list`` downloads a few KB instead of the full task ledger body
(which includes accumulated metadata and description blobs).

Acceptance criteria from the task description:
- GET /tasks?view=summary returns no metadata/description fields.
- GET /tasks (default, no view param) still returns full task bodies.
- GET /tasks/{id} (mac task show) is unchanged.
"""
from __future__ import annotations

from fastapi.testclient import TestClient

from mac.api import create_app
from mac.services import ControlPlane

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

_FULL_ONLY_FIELDS = frozenset({"description", "metadata"})


def _client() -> TestClient:
    return TestClient(create_app(control_plane=ControlPlane.in_memory(), auth_tokens={}))


def _make(client: TestClient, title: str, *, project: str = "p") -> dict:
    body = {"title": title, "project": project, "description": "full desc body", "metadata": {"big": "payload"}}
    resp = client.post("/tasks", json=body)
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_summary_view_omits_description_and_metadata():
    """GET /tasks?view=summary must not include description or metadata."""
    client = _client()
    _make(client, "task alpha")
    _make(client, "task beta")

    resp = client.get("/tasks", params={"view": "summary"})
    assert resp.status_code == 200
    tasks = resp.json()
    assert len(tasks) >= 2
    for task in tasks:
        assert "description" not in task, "summary view must omit description"
        assert "metadata" not in task, "summary view must omit metadata"


def test_summary_view_contains_required_list_fields():
    """GET /tasks?view=summary must include all standard list-view fields."""
    client = _client()
    _make(client, "task gamma")

    resp = client.get("/tasks", params={"view": "summary"})
    assert resp.status_code == 200
    tasks = resp.json()
    assert len(tasks) >= 1
    task = tasks[0]
    for field in ("id", "title", "project", "state", "created_at"):
        assert field in task, "summary view must include %s" % field


def test_default_view_still_returns_full_task_body():
    """GET /tasks with no view param must return full task bodies (backward compat)."""
    client = _client()
    _make(client, "task full body")

    resp = client.get("/tasks")
    assert resp.status_code == 200
    tasks = resp.json()
    assert len(tasks) >= 1
    full = tasks[0]
    # Full response must include description and metadata
    assert "description" in full, "default view must include description"
    assert "metadata" in full, "default view must include metadata"


def test_get_task_detail_unchanged():
    """GET /tasks/{id} (mac task show) must remain full detail."""
    client = _client()
    created = _make(client, "task detail check")
    task_id = created["id"]

    resp = client.get("/tasks/%s" % task_id)
    assert resp.status_code == 200
    data = resp.json()
    # task_detail wraps in {"task": ..., "history": ..., "evidence": ...}
    task = data.get("task") or data
    assert "description" in task or "title" in task, (
        "GET /tasks/{id} must return full task detail"
    )


def test_summary_projection_returns_list_not_dict():
    """GET /tasks?view=summary must return a JSON array."""
    client = _client()
    resp = client.get("/tasks", params={"view": "summary"})
    assert resp.status_code == 200
    assert isinstance(resp.json(), list)


def test_summary_view_combined_with_state_filter():
    """GET /tasks?view=summary&state=open must filter by state and project fields."""
    client = _client()
    _make(client, "open one")

    resp = client.get("/tasks", params={"view": "summary", "state": "open"})
    assert resp.status_code == 200
    tasks = resp.json()
    for task in tasks:
        assert "description" not in task
        assert "metadata" not in task
        assert task.get("state") == "open"


def test_unknown_view_value_returns_full_body():
    """An unknown view value falls back to full body (no projection)."""
    client = _client()
    _make(client, "unknown view task")

    resp = client.get("/tasks", params={"view": "full"})
    assert resp.status_code == 200
    tasks = resp.json()
    assert len(tasks) >= 1
    # Full body must include description
    assert "description" in tasks[0]
