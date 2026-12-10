"""One-time: rebuild tools_fts so that rowid == tool_id (2026-12-10).

tool_id is an UNINDEXED FTS5 column, so `DELETE ... WHERE tool_id=?` scanned the
whole table for every tool of an endpoint being refreshed; the ingest and every
verified submission paid that. With rowid == tool_id the delete is a lookup.
tools.id is AUTOINCREMENT, so ids are never reused and cannot collide.
Idempotent: does nothing when every rowid already equals its tool_id.
"""
import os
import sqlite3
import sys
import time

DB = sys.argv[1] if len(sys.argv) > 1 else os.getenv("NEURONTO_DB", "data/neuronto.db")
c = sqlite3.connect(DB, timeout=600, isolation_level=None)
c.execute("PRAGMA busy_timeout=600000")
bad = c.execute("SELECT count(*) FROM tools_fts WHERE rowid != CAST(tool_id AS INTEGER) "
                "OR CAST(tool_id AS INTEGER) NOT IN (SELECT id FROM tools)").fetchone()[0]
if not bad:
    print("tools_fts already keyed by tool_id; nothing to do")
    sys.exit(0)
t = time.time()
c.execute("BEGIN IMMEDIATE")
n_before = c.execute("SELECT count(*) FROM tools_fts").fetchone()[0]
c.execute("DROP TABLE IF EXISTS tools_fts_new")
c.execute("""CREATE VIRTUAL TABLE tools_fts_new USING fts5(
  tool_id UNINDEXED, entry_key UNINDEXED, name, title, description,
  tokenize='porter unicode61 remove_diacritics 2')""")
# one row per tool id; if an orphan duplicate exists keep the newest
c.execute("""INSERT INTO tools_fts_new(rowid,tool_id,entry_key,name,title,description)
             SELECT CAST(tool_id AS INTEGER), tool_id, entry_key, name, title, description
             FROM tools_fts WHERE rowid IN (SELECT max(rowid) FROM tools_fts GROUP BY tool_id)
               AND CAST(tool_id AS INTEGER) IN (SELECT id FROM tools)""")
n_after = c.execute("SELECT count(*) FROM tools_fts_new").fetchone()[0]
c.execute("DROP TABLE tools_fts")
c.execute("ALTER TABLE tools_fts_new RENAME TO tools_fts")
c.execute("COMMIT")
print(f"rebuilt tools_fts: {n_before} rows -> {n_after} (duplicates and orphans dropped: {n_before - n_after}) "
      f"in {time.time() - t:.0f}s")
