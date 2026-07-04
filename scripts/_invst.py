import sys, json
sys.path.insert(0, "src")
from mac.services import ControlPlane

cp = ControlPlane.in_memory()
big_meta = {"activity": [{"actor": "a", "summary": "s" * 5000}] * 10}
for i in range(110):
    cp.create_task("Task " + str(i), metadata=big_meta)
print("created 110 tasks")
tasks = cp.list_tasks()
print("listed:", len(tasks))
