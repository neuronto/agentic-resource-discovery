#!/usr/bin/env python3
"""One-off: fill entries_fts_map so FTS deletes go by rowid. Idempotent.

    python -m scripts.build_fts_map
Restart the web workers first so every writer maintains the map."""
import json, os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app import store

if __name__ == "__main__":
    conn = store.connect()
    conn.execute("PRAGMA busy_timeout=600000")
    print(json.dumps(store.build_fts_map(conn)))
