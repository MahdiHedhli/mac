import sys, json, os, sqlite3
sys.path.insert(0, "src")

print("TMPDIR:", os.environ.get("TMPDIR", "not set"))
print("TEMP:", os.environ.get("TEMP", "not set"))
print("TMP:", os.environ.get("TMP", "not set"))

# Test direct sqlite3 with large SELECT 
conn = sqlite3.connect(":memory:")
conn.row_factory = sqlite3.Row
conn.execute("CREATE TABLE t (id INTEGER, data TEXT)")
big = "x" * 50000
for i in range(110):
    conn.execute("INSERT INTO t VALUES (?, ?)", (i, big))

# Try to fetchall
try:
    rows = conn.execute("SELECT * FROM t ORDER BY id").fetchall()
    print(f"Direct sqlite3 fetchall: {len(rows)} rows OK")
except Exception as e:
    print(f"Direct sqlite3 fetchall failed: {e}")
    
# Try with PRAGMA temp_store = MEMORY
conn2 = sqlite3.connect(":memory:")
conn2.execute("PRAGMA temp_store = MEMORY")  
conn2.execute("CREATE TABLE t (id INTEGER, data TEXT)")
for i in range(110):
    conn2.execute("INSERT INTO t VALUES (?, ?)", (i, big))
try:
    rows2 = conn2.execute("SELECT * FROM t ORDER BY id").fetchall()
    print(f"With temp_store=MEMORY: {len(rows2)} rows OK")
except Exception as e2:
    print(f"With temp_store=MEMORY failed: {e2}")
