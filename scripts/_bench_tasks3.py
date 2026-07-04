#!/usr/bin/env python3
"""Benchmark /tasks with production-realistic data using in_memory()."""
import sys, time, json, timeit
sys.path.insert(0, "src")

from mac.services import ControlPlane

cp = ControlPlane.in_memory()

# Simulate production-realistic metadata sizes
large_activity = [
    {
        "actor": "agent_bullwinkle",
        "at": "2026-07-03T21:09:29.949108+00:00",
        "phase": "worker",
        "summary": "review diff - lots of output from codegraph " + "x"*1000,
    }
    for _ in range(10)
]

review_claims = {}
for i in range(5):
    review_claims[f"review_{i:032x}"] = {
        "checks": [{"command": "codegraph sync" + "x"*200, "status": "pass"}],
        "claimed_at": "2026-07-03T21:09:38+00:00",
        "tests": [{"stdout": "." * 4310 + "\n4310 passed", "status": "pass"}],
    }

big_metadata = {
    "acc_metadata": {"repository_contract_project": "mac", "workflow_role": "work"},
    "activity": large_activity,
    "review_claims": review_claims,
    "execution_contract": {"evidence_type": "repo_change"},
}

meta_json = json.dumps(big_metadata)
print(f"Per-task metadata size: {len(meta_json)/1024:.1f}KB")

print("Creating 110 tasks...")
for i in range(110):
    cp.create_task(
        title=f"Task {i}: Hub tunnel performance fix",
        description="Long description " * 20,
        project="mac",
        metadata=big_metadata,
    )
print("Done creating tasks")

# Benchmark list_tasks
times = []
for _ in range(20):
    t0 = time.perf_counter()
    tasks = cp.list_tasks()
    elapsed = time.perf_counter() - t0
    times.append(elapsed)

avg = sum(times) / len(times)
print(f"BEFORE: list_tasks() avg={avg*1000:.1f}ms ({len(tasks)} tasks)")

# The full API response payload
payload = json.dumps([t.to_dict() for t in tasks])
print(f"Full /tasks payload: {len(payload)/1024:.1f}KB")

# Profile breakdown: where does time go?
# 1. DB query 
t0 = time.perf_counter()
sql = "SELECT * FROM tasks ORDER BY priority DESC, created_at"
rows = cp.store.query_all(sql, ())
db_time = time.perf_counter() - t0
print(f"  DB query only: {db_time*1000:.2f}ms for {len(rows)} rows")

# 2. JSON parsing of metadata per row
meta_strings = [row["metadata"] for row in rows]
t0 = time.perf_counter()
for m in meta_strings:
    json.loads(m)
parse_time = time.perf_counter() - t0
print(f"  json.loads(metadata) x{len(rows)}: {parse_time*1000:.2f}ms")

# 3. to_dict() (which calls asdict() and re-serializes)
import dataclasses
t0 = time.perf_counter()
for task in tasks:
    dataclasses.asdict(task)
asdict_time = time.perf_counter() - t0
print(f"  asdict() x{len(tasks)}: {asdict_time*1000:.2f}ms")

# 4. json.dumps of entire response
t0 = time.perf_counter()
json.dumps([t.to_dict() for t in tasks])
serialize_time = time.perf_counter() - t0
print(f"  json.dumps(all tasks): {serialize_time*1000:.2f}ms")

print()
print("KEY INSIGHT: metadata is stored as JSON string, parsed back to dict, then re-serialized.")
print(f"  Round-trip: parse {sum(len(m) for m in meta_strings)/1024:.0f}KB -> re-serialize {len(payload)/1024:.0f}KB")
