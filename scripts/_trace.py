import sys, json
sys.path.insert(0, "src")
from mac.services import ControlPlane

cp = ControlPlane.in_memory()
big_meta = {"activity": [{"actor": "a", "summary": "s" * 5000}] * 10}

# Create tasks one at a time and test listing after each
for i in range(130):
    cp.create_task("Task " + str(i), metadata=big_meta)
    try:
        tasks = cp.list_tasks()
    except Exception as e:
        print(f"FAILED at task {i}: {e}")
        # Try to understand why
        try:
            row = cp.store.query_one("SELECT count(*) as cnt FROM tasks")
            print(f"  DB count query works: {row['cnt']}")
        except Exception as e2:
            print(f"  DB count also failed: {e2}")
        break

print("Final count:", len(tasks) if 'tasks' in dir() else "unknown")
