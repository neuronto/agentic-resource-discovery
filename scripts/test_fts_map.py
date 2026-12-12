"""entries_fts_map: after build_fts_map, reindexing and removing entries never runs a
full-table `DELETE FROM entries_fts WHERE key=?`, and FTS stays one row per entry."""
import os, sys, tempfile
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app import store

def entry(i, desc="weather forecast tool"):
    return {"identifier": f"https://ex{i}.example.org/mcp", "displayName": f"Example {i}",
            "type": "application/mcp-server+json", "description": f"{desc} number {i}",
            "url": f"https://ex{i}.example.org/mcp"}

d = tempfile.mkdtemp(); c = store.connect(os.path.join(d, "t.db")); store.init(c)
keys = [store.upsert_entry(c, entry(i), "crawl") for i in range(5)]
c.commit()
assert all(keys), keys
assert not store._fts_map_complete(c)
out = store.build_fts_map(c)
assert out["fts_rows"] == out["mapped"] == 5, out
assert store._fts_map_complete(c)

seen = []
c.set_trace_callback(seen.append)
c.execute("UPDATE entries SET description='rain radar service' WHERE key=?", (keys[1],))
store._reindex(c, keys[1])                                          # changed -> reindex
store.upsert_entry(c, entry(9), "crawl")                            # new entry
c.commit()
c.set_trace_callback(None)
scans = [s for s in seen if "DELETE FROM entries_fts WHERE key" in s]
assert not scans, scans
n = c.execute("SELECT COUNT(*), COUNT(DISTINCT key) FROM entries_fts").fetchone()
assert n[0] == n[1] == 6, n
assert c.execute("SELECT COUNT(*) FROM entries_fts_map").fetchone()[0] == 6
hit = c.execute("SELECT key FROM entries_fts WHERE entries_fts MATCH 'radar'").fetchall()
assert len(hit) == 1, hit
assert not c.execute("SELECT key FROM entries_fts WHERE entries_fts MATCH 'forecast' AND key=?",
                     (hit[0][0],)).fetchall(), "old FTS text of the changed entry survived"

seen.clear(); c.set_trace_callback(seen.append)
assert store.remove_entries(c, [keys[2], keys[3]]) == 2
c.commit(); c.set_trace_callback(None)
assert not any("FROM entries_fts\"" in s or s.strip().endswith("FROM entries_fts") for s in seen), seen
n = c.execute("SELECT COUNT(*) FROM entries_fts").fetchone()[0]
assert n == 4 == c.execute("SELECT COUNT(*) FROM entries_fts_map").fetchone()[0], n
print("test_fts_map: ok")
