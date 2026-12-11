"""remove_entries takes entries out of entries, entries_fts and the tool index, and leaves others alone;
upsert_entry refuses a site-metadata file."""
import os, sys, tempfile
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_tmp = tempfile.mkdtemp(prefix="neuronto-rm-")
os.environ["NEURONTO_DB"] = os.path.join(_tmp, "t.db")
os.environ["NEURONTO_EVENT_SINK"] = ""
from app import store  # noqa: E402

c = store.connect()
store.init(c)
a = store.upsert_entry(c, {"identifier": "urn:air:a.example:mcp:weather", "description": "Weather data."}, "crawl")
b = store.upsert_entry(c, {"identifier": "urn:air:b.example:mcp:maps", "description": "Maps and routes."}, "crawl")
c.commit()
assert a and b
junk = store.upsert_entry(c, {"identifier": "urn:air:c.example:doc:llms", "url": "https://c.example/llms.txt",
                              "description": "site file"}, "crawl")
assert junk == "", junk
fts = lambda: sorted(r[0] for r in c.execute("SELECT key FROM entries_fts"))
assert fts() == sorted([a, b])
assert store.remove_entries(c, [a, a, "urn:air:none"]) == 1
c.commit()
assert c.execute("SELECT count(*) FROM entries WHERE key=?", (a,)).fetchone()[0] == 0
assert fts() == [b]
assert store.remove_entry(c, b) is True
c.commit()
assert fts() == [] and c.execute("SELECT count(*) FROM entries").fetchone()[0] == 0
print("ok: remove_entries")
