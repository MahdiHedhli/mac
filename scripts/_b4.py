import sys, time, json, timeit
sys.path.insert(0, "src")

from mac.services import ControlPlane

cp = ControlPlane.in_memory()
print("store:", cp.store.path)

# Simulate production-realistic metadata sizes
large_activity = [{"actor": "agent_bullwinkle", "at": "2026-07-03T21:09:29Z", "summary": "work " + "x"*1000} for _ in range(10)]
review_claims = {f"review_{i:032x}": {"tests": [{"stdout": "." * 4310, "status": "pass"}]} for i in range(5)}
big_metadata = {"acc_metadata": {"project": "mac"}, "activity": large_activity, "review_claims": review_claims}
meta_json = json.dumps(big_metadata)
print(f"Per-task metadata size: {len(meta_json)/1024:.1f}KB")

for i in range(110):
    cp.create_task(f"Task {i}: Hub perf", description="desc " * 20, project="mac", metadata=big_metadata)
print("Created 110 tasks")

tasks = cp.list_tasks()
print(f"list_tasks returned {len(tasks)} tasks")
