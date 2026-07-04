"""Tests for GET /tasks?view=summary projection.

Acceptance criteria:
- GET /tasks?view=summary returns only list-view fields (no metadata/description).
- GET /tasks (no view param) still returns full task objects.
- GET /tasks/{id} (full detail) is unchanged.
- The summary projection drops metadata, description, and all other blobs.
"""
from __future__ import annotations

import os

import pytest
from fastapi.testclient import TestClient

from mac.api import create_app
from mac.services import ControlPlane

# The exact set of fields the summary projection exposes.
_SUMMARY_FIELDS = frozenset(
    {"id", "title", "project", "priority", "state", "owner_agent_id", "created_at", "updated_at", "last_updated_at"}
)


def _client() -> TestClient:
    return TestClient(create_app(control_plane=ControlPlane.in_memory()))


def _make(client: TestClient, title: str, *, project: str = "p") -> dict:
    resp = client.post(
        "/tasks",
        json={"title": title, "project": project, "description": "some long description", "metadata": {"key": "value"}},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


@pytest.fixture(autouse=True)
def _no_auth_token(monkeypatch):
    """Remove token-auth env vars so the in-memory app runs open (loopback mode)."""
    monkeypatch.delenv("MAC_API_TOKEN", raising=False)
    monkeypatch.delenv("MAC_API_TOKENS", raising=False)


def test_view_summary_omits_metadata_and_description():
    client = _client()
    _make(client, "task one")
    _make(client, "task two")

    resp = client.get("/tasks", params={"view": "summary"})
    assert resp.status_code == 200
    tasks = resp.json()
    assert len(tasks) == 2
    for task in tasks:
        assert "metadata" not in task, "metadata must be absent from summary projection"
        assert "description" not in task, "description must be absent from summary projection"
        assert "lease_id" not in task, "lease_id must be absent from summary projection"
        assert "attempt_count" not in task, "attempt_count must be absent from summary projection"


def test_view_summary_includes_required_list_fields():
    client = _client()
    created = _make(client, "my task", project="myproject")

    resp = client.get("/tasks", params={"view": "summary"})
    assert resp.status_code == 200
    tasks = resp.json()
    assert len(tasks) == 1
    task = tasks[0]
    assert task["id"] == created["id"]
    assert task["title"] == "my task"
    assert task["project"] == "myproject"
    assert "state" in task
    assert "priority" in task
    assert "created_at" in task
    assert "updated_at" in task


def test_view_summary_returns_only_expected_fields():
    client = _client()
    _make(client, "projection task")

    resp = client.get("/tasks", params={"view": "summary"})
    assert resp.status_code == 200
    tasks = resp.json()
    assert len(tasks) == 1
    extra = set(tasks[0].keys()) - _SUMMARY_FIELDS
    assert not extra, "unexpected fields in summary projection: %s" % sorted(extra)


def test_no_view_param_returns_full_task():
    client = _client()
    _make(client, "full task", project="p")

    resp = client.get("/tasks")
    assert resp.status_code == 200
    tasks = resp.json()
    assert len(tasks) == 1
    task = tasks[0]
    # Full response must include metadata and description.
    assert "metadata" in task
    assert "description" in task


def test_view_summary_with_state_filter():
    client = _client()
    _make(client, "open task")

    resp = client.get("/tasks", params={"view": "summary", "state": "open"})
    assert resp.status_code == 200
    tasks = resp.json()
    assert len(tasks) == 1
    assert "metadata" not in tasks[0]


def test_get_task_detail_unaffected_by_summary_projection():
    client = _client()
    created = _make(client, "detail task")
    task_id = created["id"]

    # GET /tasks/{id} must return full detail including metadata/description.
    resp = client.get("/tasks/%s" % task_id)
    assert resp.status_code == 200
    data = resp.json()
    if isinstance(data, dict) and "task" in data:
        task = data["task"]
    else:
        task = data
    assert isinstance(task, dict), "expected task dict from GET /tasks/{id}"
    assert "metadata" in task, "GET /tasks/{id} must include metadata"
    assert "description" in task, "GET /tasks/{id} must include description"


def test_view_summary_empty_ledger():
    client = _client()
    resp = client.get("/tasks", params={"view": "summary"})
    assert resp.status_code == 200
    assert resp.json() == []
