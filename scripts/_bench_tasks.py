#!/usr/bin/env python3
"""Benchmark /tasks endpoint performance with a realistic dataset."""
import sys, time, json
sys.path.insert(0, "src")

from mac.services import ControlPlane
from mac.models import Task

# Create test control plane
cp = ControlPlane.in_memory()

# Create 110 tasks with realistic metadata (some with large metadata)
print("Creating 110 tasks with realistic metadata...")
t0 = time.perf_counter()
for i in range(110):
    metadata = {
        "acc_metadata": {"repository_contract_project": "mac", "workflow_role": "work"},
        "activity": [
            {"actor": f"agent_{j}", "at": "2026-07-04T10:00:00+00:00", "summary": "did some work on task " + "x" * 200}
            for j in range(5)
        ],
        "execution_contract": {
            "evidence_type": "repo_change",
            "quality": "strong",
            "repository_contract": {"bootstrap": {"command": "python3 scripts/bootstrap-project.py"}},
        },
    }
    cp.create_task(
        title=f"Task {i}: Some performance work item with a longer title",
        description="Long description " * 50,
        project="mac",
        metadata=metadata,
    )
create_time = time.perf_counter() - t0
print(f"Created 110 tasks in {create_time:.3f}s")

# Benchmark list_tasks
n_reps = 20
times = []
for _ in range(n_reps):
    t0 = time.perf_counter()
    tasks = cp.list_tasks()
    elapsed = time.perf_counter() - t0
    times.append(elapsed)

avg = sum(times) / len(times)
p95 = sorted(times)[int(0.95 * len(times))]
print(f"list_tasks() - avg={avg*1000:.1f}ms p95={p95*1000:.1f}ms (n={len(tasks)} tasks)")

# Benchmark to_dict()
task = tasks[0]
n_reps2 = 1000
t0 = time.perf_counter()
for _ in range(n_reps2):
    task.to_dict()
elapsed = time.perf_counter() - t0
print(f"to_dict() per call: {elapsed/n_reps2*1000:.3f}ms (x{n_reps2})")

# Size of response
payload = json.dumps([t.to_dict() for t in tasks])
print(f"Full /tasks JSON response size: {len(payload)/1024:.1f}KB")

# Check description size
print(f"Task 0 description length: {len(tasks[0].description)} chars")
print(f"Task 0 metadata keys: {list(tasks[0].metadata.keys())[:5]}")
