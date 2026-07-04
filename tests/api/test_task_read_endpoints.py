"""HTTP endpoints for task ready/search/stats (parity-ready-http-01).

These let `mac task ready/search/stats` work against the hub instead of
requiring --db (direct SQLite).
"""
from __future__ import annotations

import json
import time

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


def test_list_tasks_compact_default_omits_description_and_metadata():
    """GET /tasks default (full=false) returns compact records without
    description or metadata, reducing payload size for large task lists."""
    client = _client()
    big_meta = {
        "activity": [{"actor": "agent", "summary": "x" * 5000}] * 5,
        "review_claims": {"r" * 32: {"tests": [{"stdout": "." * 4000}]}},
    }
    _make(client, "compact task", project="perf", description="long desc " * 50,
          metadata=big_meta)

    # Default (compact) response
    resp = client.get("/tasks")
    assert resp.status_code == 200
    tasks = resp.json()
    assert len(tasks) == 1
    t = tasks[0]
    # Compact record has all scheduling fields
    assert t["title"] == "compact task"
    assert t["state"] == "open"
    assert t["project"] == "perf"
    assert "last_updated_at" in t
    # But NOT description or metadata
    assert "description" not in t
    assert "metadata" not in t

    # full=true restores the complete payload
    full_resp = client.get("/tasks", params={"full": "true"})
    assert full_resp.status_code == 200
    full_tasks = full_resp.json()
    assert len(full_tasks) == 1
    ft = full_tasks[0]
    assert "description" in ft
    assert "metadata" in ft
    assert ft["metadata"]["activity"][0]["summary"].startswith("x")

    # Compact payload is substantially smaller
    compact_size = len(json.dumps(tasks))
    full_size = len(json.dumps(full_tasks))
    assert compact_size < full_size, (
        "compact payload (%d bytes) should be smaller than full (%d bytes)"
        % (compact_size, full_size)
    )


def test_list_tasks_compact_performance_under_two_seconds():
    """GET /tasks with 50 large-metadata tasks completes in under 2 seconds
    (validates the 10s TTFB fix for hub/tasks endpoint performance).

    Root cause: task metadata blobs can be 10-50 KB each; fetching 110 tasks
    with full=true parses and re-serialises up to 5.5 MB of JSON per request.
    The compact default skips those blobs entirely.
    """
    cp = ControlPlane.in_memory()
    client = TestClient(create_app(control_plane=cp))

    # Each task has ~30 KB of metadata (realistic: review_claims + activity logs)
    heavy_meta = {
        "activity": [{"actor": "agent", "summary": "diff output " + "x" * 3000}] * 5,
        "review_claims": {
            f"review_{i:032x}": {
                "tests": [{"stdout": "." * 4310 + "\n4310 passed"}],
                "work_summary": "summary " * 100,
            }
            for i in range(3)
        },
    }

    for i in range(50):
        cp.create_task(
            title=f"perf task {i}",
            description="description " * 20,
            project="mac",
            metadata=heavy_meta,
        )

    # Compact (default) must be fast
    t0 = time.perf_counter()
    resp = client.get("/tasks")
    elapsed_compact = time.perf_counter() - t0
    assert resp.status_code == 200
    assert len(resp.json()) == 50
    # Under 2 seconds even on slow in-memory test infrastructure
    assert elapsed_compact < 2.0, (
        "GET /tasks (compact) took %.2fs for 50 tasks — should be under 2s" % elapsed_compact
    )
