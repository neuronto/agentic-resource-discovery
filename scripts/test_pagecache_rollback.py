#!/usr/bin/env python3
"""A failed page-cache write must not keep the cache write-locked.

    python scripts/test_pagecache_rollback.py
"""
import os, sqlite3, sys, tempfile
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_tmp = tempfile.mkdtemp(prefix="neuronto-pcrb-")
os.environ["NEURONTO_PAGECACHE_DB"] = os.path.join(_tmp, "pagecache.db")
os.environ.setdefault("NEURONTO_DB", os.path.join(_tmp, "neuronto.db"))
os.environ["NEURONTO_EVENT_SINK"] = ""
from app import pagecache as R  # noqa: E402

R.cached("warm", 60, lambda: "<p>a</p>")          # creates the schema and the connection
real, calls = R.stamp, {"n": 0}
def flaky():
    calls["n"] += 1
    if calls["n"] > 1:                             # _k() passes, the query after the INSERT fails
        raise RuntimeError("simulated failure mid-write")
    return real()
R.stamp = flaky
R._write("page", "<p>b</p>")                       # must swallow the error AND end the transaction
R.stamp = real
other = sqlite3.connect(os.environ["NEURONTO_PAGECACHE_DB"], timeout=0.2, isolation_level=None)
try:
    other.execute("BEGIN IMMEDIATE"); other.execute("ROLLBACK"); ok = True
except sqlite3.OperationalError:
    ok = False
assert calls["n"] > 1, "failure was not injected"
assert ok, "a failed write left the page cache write-locked"
print("ok: failed page-cache write releases the lock")
