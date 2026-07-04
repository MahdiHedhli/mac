"""HTTP endpoints for task ready/search/stats (parity-ready-http-01).

These let `mac task ready/search/stats` work against the hub instead of
requiring --db (direct SQLite).
"""
from __future__ import annotations

from fastapi.testclient import TestClient

from mac.api import create_app
from mac.services import ControlPlane


def _client() -> TestClient:
    return TestClient(create_app(control_plane=ControlPlane.in_memory()))


def _make(client, title, project=None, **extra):
    body = {"title": title}
    if project is not None:
        body["project"] = project
    body.update(extra)
    resp = client.post("/tasks", json=body)
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_ready_endpoint_lists_open_unclaimed_and_is_not_shadowed_by_task_id():
    client = _client()
    a = _make(client, "alpha task", project="alpha")
    _make(client, "beta task", project="beta")

    ready = client.get("/tasks/ready")
    assert ready.status_code == 200
    titles = {t["title"] for t in ready.json()}
    assert {"alpha task", "beta task"} <= titles

    # /tasks/ready must not be captured by /tasks/{task_id}; the real id still works.
    assert client.get("/tasks/ready").json().__class__ is list
    assert client.get(f"/tasks/{a['id']}").json()["task"]["id"] == a["id"]


def test_ready_endpoint_filters_by_project_and_limit():
    client = _client()
    _make(client, "a1", project="alpha")
    _make(client, "b1", project="beta")
    scoped = client.get("/tasks/ready", params={"project": "alpha"}).json()
    assert {t["project"] for t in scoped} == {"alpha"}
    assert len(client.get("/tasks/ready", params={"limit": 1}).json()) == 1


def test_ready_endpoint_excludes_tasks_with_unmet_dependencies():
    client = _client()
    parent = _make(client, "parent", project="p")
    _make(client, "child", project="p", dependencies=[parent["id"]])
    ready_titles = {t["title"] for t in client.get("/tasks/ready").json()}
    assert "parent" in ready_titles
    assert "child" not in ready_titles  # blocked until parent completes


def test_search_endpoint_matches_title_and_filters_project():
    client = _client()
    _make(client, "searchable alpha thing", project="alpha")
    _make(client, "searchable beta thing", project="beta")
    _make(client, "unrelated", project="alpha")
    hits = client.get("/tasks/search", params={"q": "searchable"}).json()
    assert {t["title"] for t in hits} == {"searchable alpha thing", "searchable beta thing"}
    scoped = client.get("/tasks/search", params={"q": "searchable", "project": "alpha"}).json()
    assert {t["title"] for t in scoped} == {"searchable alpha thing"}


def test_stats_endpoint_counts_by_state_and_filters_project():
    client = _client()
    _make(client, "o1", project="alpha")
    _make(client, "o2", project="alpha")
    _make(client, "o3", project="beta")
    allstats = client.get("/tasks/stats").json()
    assert allstats.get("open") == 3
    scoped = client.get("/tasks/stats", params={"project": "alpha"}).json()
    assert scoped == {"open": 2}


def test_list_tasks_default_compact_omits_blobs():
    """GET /tasks default (no ?full=true) returns compact rows without metadata/description."""
    client = _client()
    t = _make(client, "my compact task", project="demo",
               description="this is a long description", metadata={"extra": "data"})
    tasks = client.get("/tasks").json()
    assert len(tasks) == 1
    row = tasks[0]
    # Core scalar fields present
    assert row["id"] == t["id"]
    assert row["title"] == "my compact task"
    assert row["project"] == "demo"
    assert row["state"] == "open"
    assert "last_updated_at" in row
    # Blobs NOT included in compact list
    assert "metadata" not in row
    assert "description" not in row
    assert "required_capabilities" not in row
    assert "dependencies" not in row


def test_list_tasks_full_includes_blobs():
    """GET /tasks?full=true returns complete task dicts including metadata/description."""
    client = _client()
    t = _make(client, "full task", project="demo",
               description="long desc", metadata={"key": "val"})
    tasks = client.get("/tasks", params={"full": "true"}).json()
    assert len(tasks) == 1
    row = tasks[0]
    assert row["id"] == t["id"]
    # Full mode includes all fields
    assert "metadata" in row
    assert "description" in row
    assert row["description"] == "long desc"


def test_list_tasks_compact_state_filter():
    """GET /tasks?state=open in compact mode still filters by state."""
    client = _client()
    a = _make(client, "task a")
    # transition task a to cancelled (reachable directly from open)
    client.post(f"/tasks/{a['id']}/transition",
                json={"actor": "test", "target_state": "cancelled", "reason": "done"})
    _make(client, "task b")  # stays open

    open_tasks = client.get("/tasks", params={"state": "open"}).json()
    open_ids = {t["id"] for t in open_tasks}
    assert a["id"] not in open_ids

    cancelled_tasks = client.get("/tasks", params={"state": "cancelled"}).json()
    assert any(t["id"] == a["id"] for t in cancelled_tasks)
