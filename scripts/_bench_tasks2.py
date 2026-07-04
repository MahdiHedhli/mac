#!/usr/bin/env python3
"""Benchmark with production-realistic metadata sizes."""
import sys, time, json, os, tempfile, timeit
sys.path.insert(0, "src")

from mac.store import SQLiteStore
from mac.services import ControlPlane

tmpdir = tempfile.mkdtemp()
dbpath = os.path.join(tmpdir, "test.db")
cp = ControlPlane(SQLiteStore(dbpath), secret_key="test-key-with-enough-entropy-32+chars")

# Use production-realistic metadata sizes: real task metadata is 5-50KB each
# (the task we're working on is 51KB!)
large_activity = [
    {
        "actor": "agent_bullwinkle",
        "at": "2026-07-03T21:09:29.949108+00:00",
        "phase": "worker",
        "summary": "review diff..." + "x"*1000,
    }
    for _ in range(10)
]

review_claims = {}
for i in range(5):
    review_claims[f"review_{i:032x}"] = {
        "checks": [{"command": "codegraph sync " + "x"*200, "status": "pass"}],
        "claimed_at": "2026-07-03T21:09:38+00:00",
        "tests": [{"stdout": "." * 4310 + "\n4310 passed", "status": "pass"}],
        "work_summary": "lots of work " * 100,
    }

big_metadata = {
    "acc_metadata": {"repository_contract_project": "mac", "workflow_role": "work"},
    "activity": large_activity,
    "review_claims": review_claims,
    "execution_contract": {
        "evidence_type": "repo_change",
        "repository_contract": {"bootstrap": {"command": "python3 scripts/bootstrap-project.py"}},
    },
}

meta_json = json.dumps(big_metadata)
print(f"Per-task metadata size: {len(meta_json)/1024:.1f}KB")

print("Creating 110 tasks with large metadata...")
t0 = time.perf_counter()
for i in range(110):
    cp.create_task(
        title=f"Task {i}: Hub tunnel performance fix",
        description="Long description that captures all the details " * 20,
        project="mac",
        metadata=big_metadata,
    )
create_time = time.perf_counter() - t0
print(f"Created in {create_time:.3f}s")

# Benchmark list_tasks (DB query + Task object construction)
times = []
for _ in range(10):
    t0 = time.perf_counter()
    tasks = cp.list_tasks()
    elapsed = time.perf_counter() - t0
    times.append(elapsed)

avg = sum(times) / len(times)
print(f"list_tasks() avg={avg*1000:.1f}ms ({len(tasks)} tasks)")

# What percentage of time is JSON parsing of metadata?
parse_time = timeit.timeit(lambda: json.loads(meta_json), number=1000) / 1000
print(f"json.loads(metadata) per task: {parse_time*1000:.3f}ms x110 = {parse_time*110*1000:.1f}ms")

# What is the total payload size?
payload = json.dumps([t.to_dict() for t in tasks])
print(f"Full /tasks JSON response size: {len(payload)/1024:.1f}KB")

total_meta_size = sum(len(json.dumps(t.metadata)) for t in tasks)
print(f"Total metadata size across 110 tasks: {total_meta_size/1024:.1f}KB")

# Also time the HTTP overhead via FastAPI test client
from fastapi.testclient import TestClient
from mac.api import create_app
app = create_app(control_plane=cp)
client = TestClient(app)

times2 = []
for _ in range(5):
    t0 = time.perf_counter()
    resp = client.get("/tasks")
    elapsed = time.perf_counter() - t0
    times2.append(elapsed)
    assert resp.status_code == 200

avg2 = sum(times2) / len(times2)
print(f"GET /tasks via HTTP test client: avg={avg2*1000:.1f}ms")
