"""pipeline_start/pipeline_end survive another writer holding the database
longer than the busy timeout, and leave no transaction open."""
import os, sqlite3, sys, tempfile, threading, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app import store

d = tempfile.mkdtemp(); p = os.path.join(d, "t.db")
c = store.connect(p); store.init(c)
c.execute("PRAGMA busy_timeout=200")
rid = store.pipeline_start(c, "evalgate")

other = sqlite3.connect(p, timeout=1, check_same_thread=False)
other.execute("BEGIN IMMEDIATE")
threading.Timer(1.5, other.rollback).start()     # holds the write lock 1.5 s, > 200 ms
t0 = time.time()
store._bookkeep(c, "UPDATE pipeline_runs SET ended=?, outcome=? WHERE id=?",
                (int(time.time()), "ok", rid), tries=10, wait_s=0.3)
assert time.time() - t0 >= 1.0, "should have waited for the other writer"
assert c.execute("SELECT outcome FROM pipeline_runs WHERE id=?", (rid,)).fetchone()[0] == "ok"
assert not c.in_transaction, "left a transaction open"
x = sqlite3.connect(p, timeout=1); x.execute("BEGIN IMMEDIATE"); x.rollback()
print("test_pipeline_bookkeep: ok")
