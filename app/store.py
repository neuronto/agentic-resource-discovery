"""SQLite storage and lexical retrieval.

SQLite with FTS5 rather than a vector database, deliberately. The latency claim
is sub-200 ms on a 2-core box, and an in-process BM25 index costs no network
hop, no second daemon and no memory we do not have. Ranking quality comes from
field weighting and a score transform that actually separates (see rank.py),
not from bolting on a heavier engine.
"""
from __future__ import annotations

import hashlib
import json
import re
import queue
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from . import config, payments
from .normalize import dedupe_key, media_family, normalize_identifier, publisher_of

# Stored input schemas are capped so one giant tool cannot bloat the index.
_SCHEMA_MAX = 8000

_SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;

CREATE TABLE IF NOT EXISTS entries (
  key            TEXT PRIMARY KEY,   -- dedupe_key: identity across registries
  identifier     TEXT NOT NULL,      -- normalised urn:air:...
  identifier_raw TEXT,               -- exactly what the publisher wrote
  display_name   TEXT,
  description    TEXT,
  type_raw       TEXT,               -- their spelling, never rewritten
  type_family    TEXT,               -- ours, for matching
  url            TEXT,
  publisher      TEXT,
  tags           TEXT,               -- json array
  capabilities   TEXT,               -- json array
  rep_queries    TEXT,               -- json array; the strongest ranking signal
  trust_identity TEXT,
  version        TEXT,
  sources        TEXT,               -- json array of registries that carry it
  first_seen     INTEGER,
  updated_at     INTEGER,
  -- liveness
  live           INTEGER,            -- 1 alive, 0 dead, NULL never probed
  live_status    INTEGER,
  live_ms        INTEGER,
  live_checked   INTEGER
);
CREATE INDEX IF NOT EXISTS idx_entries_family    ON entries(type_family);
CREATE INDEX IF NOT EXISTS idx_entries_publisher ON entries(publisher);
CREATE INDEX IF NOT EXISTS idx_entries_live      ON entries(live);
CREATE INDEX IF NOT EXISTS idx_entries_updated   ON entries(updated_at);
CREATE INDEX IF NOT EXISTS idx_entries_display_name ON entries(display_name);  -- /agents orders by these: without them every page was a 500 MB temp sort (2026-12-10)
CREATE INDEX IF NOT EXISTS idx_entries_first_seen ON entries(first_seen);
-- 2026-12-10: the submission listing check looked up
-- url and owner_domain on every submission; without these it scanned entries.
CREATE INDEX IF NOT EXISTS idx_entries_url ON entries(url);
CREATE INDEX IF NOT EXISTS idx_entries_facets ON entries(key, type_raw, type_family, publisher);
-- idx_entries_owner_domain is created in init(), after _ADD_COLUMNS adds the column.

-- Separate columns so rank.py can weight them independently. An entry is found
-- through its representative queries far more often than through its name, and
-- FTS5 cannot express that without the split.
--
-- `tool_text` is the verified tool surface: the real tool names and descriptions
-- read back off the running server, not the publisher's prose. Every other
-- registry indexes the marketing blurb; this column is the thing an agent
-- actually has to match on.
CREATE VIRTUAL TABLE IF NOT EXISTS entries_fts USING fts5(
  key UNINDEXED, display_name, description, rep_queries, tags, capabilities,
  tool_text,
  tokenize='porter unicode61 remove_diacritics 2'
);

CREATE TABLE IF NOT EXISTS registries (
  id TEXT PRIMARY KEY, name TEXT, search_url TEXT, source TEXT,
  entries_seen INTEGER DEFAULT 0, last_ok INTEGER, last_ms INTEGER
);

CREATE TABLE IF NOT EXISTS crawl_seen (
  domain TEXT PRIMARY KEY, last_crawl INTEGER, status TEXT, entries INTEGER,
  manifest_path TEXT           -- which well-known path actually served it
);

CREATE TABLE IF NOT EXISTS stats (k TEXT PRIMARY KEY, v TEXT);

-- Query log. A discovery service that cannot say what it was asked has no way
-- to know whether its index matches demand, and the front page has nothing
-- true to show. Text only, no client identifiers: what was asked is a product
-- signal, who asked is not our business.
CREATE TABLE IF NOT EXISTS searches (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  q TEXT, mode TEXT, results INTEGER, ms INTEGER, federated INTEGER, ts INTEGER
);
CREATE INDEX IF NOT EXISTS idx_searches_ts ON searches(ts);

-- Verified tools. One row per tool actually returned by `tools/list` on a live
-- MCP endpoint. Every registry in this field indexes servers; the tool names and
-- input schemas an agent must match on exist in no other index. A tool here is
-- evidence, not a claim: it was read off the running server at `checked`.
CREATE TABLE IF NOT EXISTS tools (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  entry_key    TEXT NOT NULL,          -- FK to entries.key
  name         TEXT NOT NULL,
  title        TEXT,
  description  TEXT,
  input_schema TEXT,                   -- json, verbatim
  checked      INTEGER,
  UNIQUE(entry_key, name)
);
CREATE INDEX IF NOT EXISTS idx_tools_entry ON tools(entry_key);
CREATE INDEX IF NOT EXISTS idx_tools_name  ON tools(name);

CREATE VIRTUAL TABLE IF NOT EXISTS tools_fts USING fts5(
  tool_id UNINDEXED, entry_key UNINDEXED, name, title, description,
  tokenize='porter unicode61 remove_diacritics 2'
);

-- Dense vectors for the semantic leg. Stored as raw float32 so the whole matrix
-- loads with one read and no per-row parse.
CREATE TABLE IF NOT EXISTS vectors (
  key   TEXT PRIMARY KEY,
  model TEXT,
  dim   INTEGER,
  vec   BLOB,
  ts    INTEGER
);

-- The dense leg's second vector: an entry embedded from its TOOLS alone.
--
-- Its own table rather than a `kind` column on `vectors`, for the same reason
-- private entries got their own table: a flag is a thing every query has to
-- remember to filter, and the queries that forget are the ones that leak. Two
-- tables cannot be confused with each other.
--
-- Why a second vector at all: `text_for` gives one 4000-character budget to
-- prose and tool text together, so a server with 790 operations has almost all
-- of them truncated away, and the truncated ones are exactly the verbs an agent
-- searches by. Tools get their own budget here. Keyed by entry, not by tool:
-- one vector per tool would be roughly twenty times the data for a signal that
-- is consumed per entry anyway, and similarity over a bag of 790 operations is
-- mush -- past a point, adding operations makes a vector LESS discriminating.
CREATE TABLE IF NOT EXISTS tool_vectors (
  key   TEXT PRIMARY KEY,          -- entry key, not tool id
  model TEXT,
  dim   INTEGER,
  vec   BLOB,
  n     INTEGER,                   -- tools distilled into this vector
  ts    INTEGER
);

-- ARD adoption: does a host that ships a callable resource also publish a
-- manifest? Measured, not asserted.
CREATE TABLE IF NOT EXISTS adoption (
  host        TEXT PRIMARY KEY,
  has_manifest INTEGER,               -- 1 yes, 0 no
  status       INTEGER,
  entries      INTEGER,
  notable      INTEGER DEFAULT 0,     -- 1 = on the watchlist we publish
  checked      INTEGER,
  path         TEXT                   -- which well-known path actually served it
);
CREATE INDEX IF NOT EXISTS idx_adoption_notable ON adoption(notable);

-- Observation history. The liveness and introspection columns on `entries` hold
-- only the latest value and are overwritten on every probe, which silently
-- destroys the one asset that cannot be rebuilt later: the time series. An
-- index can be re-crawled; a year of "was this endpoint up, and how many tools
-- did it expose" cannot be reconstructed after the fact.
--
-- Transitions only, not every sample. A probe that agrees with the last
-- recorded state writes nothing, so a stable endpoint costs one row per change
-- rather than one row per hour, and the table answers "when did this change"
-- exactly rather than approximately.
CREATE TABLE IF NOT EXISTS observations (
  id        INTEGER PRIMARY KEY AUTOINCREMENT,
  entry_key TEXT NOT NULL,
  ts        INTEGER NOT NULL,
  kind      TEXT NOT NULL,        -- liveness | introspect
  live      INTEGER,
  status    INTEGER,              -- http status, liveness only
  ms        INTEGER,
  tools     INTEGER,              -- verified tool count, introspect only
  auth      INTEGER,
  detail    TEXT                  -- mcp_status for introspect
);
CREATE INDEX IF NOT EXISTS idx_obs_entry ON observations(entry_key, ts);
CREATE INDEX IF NOT EXISTS idx_obs_ts    ON observations(ts);

-- Impressions: which entries a query actually returned, and where they ranked.
-- Without this we can log that somebody searched for "pdf" but never tell a
-- publisher which queries surfaced their resource, which is the whole of the
-- reporting product. Capped to the visible page, and carries no identifier of
-- who asked: what was asked is a product signal, who asked is not our business.
CREATE TABLE IF NOT EXISTS impressions (
  search_id INTEGER NOT NULL,
  entry_key TEXT NOT NULL,
  rank      INTEGER NOT NULL,
  score     INTEGER,
  ts        INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_imp_entry ON impressions(entry_key, ts);
CREATE INDEX IF NOT EXISTS idx_imp_search ON impressions(search_id);

-- Proven domain ownership. A TXT record survives a change of hosting and is
-- the same mechanism the MCP registry uses for namespaces, so a publisher who
-- has done it once already understands it.
CREATE TABLE IF NOT EXISTS claims (
  domain      TEXT PRIMARY KEY,
  token       TEXT,
  verified    INTEGER DEFAULT 0,
  verified_at INTEGER,
  created     INTEGER
);

-- Keys are scoped to one verified domain and grant exactly one privilege:
-- seeing and writing that domain's private entries. Nothing global.
CREATE TABLE IF NOT EXISTS api_keys (
  key       TEXT PRIMARY KEY,
  domain    TEXT NOT NULL,
  label     TEXT,
  created   INTEGER,
  last_used INTEGER
);
CREATE INDEX IF NOT EXISTS idx_keys_domain ON api_keys(domain);

-- Benchmark runs. Kept so a published number can always be traced to the run
-- that produced it.
CREATE TABLE IF NOT EXISTS bench_runs (
  id       INTEGER PRIMARY KEY AUTOINCREMENT,
  ts       INTEGER,
  tasks    INTEGER,
  k        INTEGER,
  results  TEXT                       -- json: per-target metrics
);

-- An organisation's internal services, in a table of their own.
--
-- These were briefly kept in `entries` behind a `visibility` column. That was
-- wrong twice over. It leaked: every public count is a plain COUNT(*) over
-- `entries`, so a private row silently joined the published totals, and sealing
-- it would have meant adding the same predicate to thirty queries and to every
-- query written afterwards. And it modelled them as the same kind of thing when
-- they are not: an internal endpoint sits behind the customer's firewall, so it
-- can never be liveness-probed, introspected or embedded the way a public
-- resource is. Kept apart, a public query cannot reach them by construction,
-- and the crawl pipelines cannot waste probes on hosts they will never reach.
CREATE TABLE IF NOT EXISTS private_entries (
  key          TEXT PRIMARY KEY,
  owner_domain TEXT NOT NULL,
  identifier   TEXT,
  display_name TEXT,
  description  TEXT,
  url          TEXT,
  type_raw     TEXT,
  type_family  TEXT,
  tags         TEXT,
  capabilities TEXT,
  rep_queries  TEXT,
  created      INTEGER
);
CREATE INDEX IF NOT EXISTS idx_private_owner ON private_entries(owner_domain);
-- Every publisher lookup is `lower(publisher)=?`, which the plain index on
-- publisher cannot serve: it was a full scan on each demand report, badge and
-- publisher page. An expression index matches the query as written.
CREATE INDEX IF NOT EXISTS idx_entries_publisher_lower ON entries(lower(publisher));

CREATE VIRTUAL TABLE IF NOT EXISTS private_fts USING fts5(
  key UNINDEXED, display_name, description, rep_queries, tags, tokenize='porter'
);

-- Materialised index statistics (internal/ARCHITECTURE.md, "Read path, write path
-- and the job pipeline"). Every aggregate a page or an API reports is computed out
-- of the request path by `refresh_stats`, which the writing jobs call, and read
-- here in O(1). One row per group, so a writer refreshes only what it changed.
-- Public counts are computed over `entries` only, never `private_entries`.
CREATE TABLE IF NOT EXISTS index_stats (
  grp         TEXT PRIMARY KEY,
  computed_at INTEGER NOT NULL,
  took_ms     INTEGER NOT NULL,
  data        TEXT NOT NULL
);

-- One row per pipeline stage run: what ran, when, and how it ended. `outcome` is
-- ok | regression | instrument | lock_timeout | error, so a gate that could not run
-- is never reported as a gate that failed. /health reads the last good ingest here.
CREATE TABLE IF NOT EXISTS pipeline_runs (
  id       INTEGER PRIMARY KEY AUTOINCREMENT,
  stage    TEXT NOT NULL,
  started  INTEGER NOT NULL,
  ended    INTEGER,
  outcome  TEXT,
  cause    TEXT,
  detail   TEXT
);
CREATE INDEX IF NOT EXISTS idx_pipeline_stage ON pipeline_runs(stage, ended);
"""

# Columns added after the first deployment. SQLite has no "ADD COLUMN IF NOT
# EXISTS", so this is applied by inspection in `init`.
_ADD_COLUMNS = {
    # The last time any source listed this entry. `updated_at` is the last time
    # something about it CHANGED; before 2026-11-04 every re-sighting rewrote the
    # row and its full-text document, which made one registry walk take 2.5 hours.
    "seen_at":         "INTEGER",
    # The publisher's own `updatedAt` (RFC 3339). ARD 1.0 (5.3.2) requires a result to
    # carry it when the entry has one, so a merging registry can order versions.
    "entry_updated":   "TEXT",
    # Vestigial: private entries were briefly stored here behind these two
    # columns before moving to `private_entries`. Retained only so the one-time
    # migration in `init` can find any row left over from that design, and as a
    # belt-and-braces filter in search. Nothing writes them any more.
    "visibility":      "TEXT",
    "owner_domain":    "TEXT",
    "mcp_checked":     "INTEGER",   # when we last introspected
    "mcp_tools":       "INTEGER",   # verified tool count
    "mcp_auth":        "INTEGER",   # 1 = endpoint demanded credentials
    "mcp_server_name": "TEXT",      # serverInfo.name it reported
    "mcp_status":      "TEXT",      # ok | auth | error:<kind>
    # Reliability counters. `observations` deliberately stores state CHANGES,
    # which answers "when did this break" exactly but throws the denominator
    # away: an endpoint probed hourly for a month and always up leaves one row,
    # indistinguishable from one probed once. Uptime needs the count of probes,
    # so the probe loop keeps it here, O(1) per probe and no row growth.
    "probe_n":         "INTEGER NOT NULL DEFAULT 0",   # probes attempted
    "probe_ok":        "INTEGER NOT NULL DEFAULT 0",   # probes that answered
    "probe_first":     "INTEGER",                      # first probe, unix ts
    "probe_ms_sum":    "INTEGER NOT NULL DEFAULT 0",   # summed ms of answering probes
    # Payment terms (payments.py). What a manifest declares and what the
    # endpoint's own 402 said are stored apart and never overwrite each other;
    # the combined view and its three filterable columns are derived from both.
    "pay_declared":    "TEXT",      # json, from the manifest
    "pay_live":        "TEXT",      # json, from the endpoint's own 402, with `checked`
    "pay_terms":       "TEXT",      # json, payments.merge of the two
    "pay_protocols":   "TEXT",      # "x402,mpp"; NULL when no requirement is known
    "pay_price":       "REAL",      # cheapest known call, in dollars
    "pay_networks":    "TEXT",      # "base,solana"
    # Provenance of representativeQueries. The spec defines the field as the
    # publisher's statement of what they want to be found for, and we also
    # synthesise queries for aggregator entries that never had any (the first
    # sentence of a description, "<name> for this task"). Both are useful for
    # MATCHING, but only the first may be presented as, or graded as, what a
    # publisher wrote. They used to share one unioned column, and on 2026-09-23
    # 7,530 of 7,898 queries on entries that also carried a publisher-declared
    # source turned out to be ours.
    #
    # `rq_sources` is the truth: {source: {"d": [declared], "i": [inferred]}},
    # each source's latest statement REPLACING only its own slot, so a query a
    # publisher deletes stops matching instead of living forever in a union.
    # `rep_queries` (all of it, for matching) and `rep_queries_declared` (the
    # publisher's words only, for everything that makes a claim) are derived.
    "rq_sources":           "TEXT",
    "rep_queries_declared": "TEXT",
}


def connect(path: Path | None = None) -> sqlite3.Connection:
    p = Path(path or config.DB_PATH)
    p.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(str(p), timeout=45, check_same_thread=False)
    c.row_factory = sqlite3.Row
    # Long maintenance jobs run alongside a web process that writes a row on
    # every search. Eight seconds was not enough patience: it killed a domain
    # crawl at 62,000 of 372,058 and lost a nine minute benchmark run, both on
    # `database is locked`. WAL already allows concurrent readers, so waiting
    # here costs nothing that matters and prevents losing hours of work.
    c.execute("PRAGMA busy_timeout=45000")
    # WAL plus NORMAL is the standard production setting: a commit no longer
    # waits for an fsync, the file cannot be corrupted by a crash, and at worst
    # the last few transactions before a power loss are lost. With FULL, every
    # logged search paid an fsync on the request path; measured as ten
    # concurrent searches taking 1.2 seconds each where one takes forty ms.
    c.execute("PRAGMA synchronous=NORMAL")
    return c


_tls = threading.local()
_tls_lock = threading.Lock()
_tls_ready = False


def tls_conn() -> sqlite3.Connection:
    """A connection for the calling thread, schema initialised exactly once.

    SQLite serialises every statement on a connection behind its own mutex, so
    one shared connection makes readers queue however many threads there are.
    One per thread is cheap and lets WAL do what it exists for.
    """
    global _tls_ready
    c = getattr(_tls, "conn", None)
    if c is not None:
        return c
    c = connect()
    with _tls_lock:
        if not _tls_ready:
            init(c)
            _tls_ready = True
    # The request path only reads. Every index write from a request runs in a
    # thread on a fresh connection (`main._index_write`), because a connection
    # that holds a read snapshot and then writes into a held lock is refused
    # at once: SQLite skips the busy handler to avoid a deadlock, so the 45 s
    # timeout above was never consulted and a publisher was refused in 200 ms
    # (2026-09-01). `query_only` makes that rule unbreakable rather than
    # remembered: a write on this connection raises instead of contending.
    c.execute("PRAGMA query_only=1")
    _tls.conn = c
    return c


def init(conn: sqlite3.Connection) -> None:
    conn.executescript(_SCHEMA)
    _migrate(conn)
    _migrate_private(conn)
    conn.commit()


def _migrate_private(conn: sqlite3.Connection) -> int:
    """Move any row left over from the visibility-column design.

    Private entries used to live in `entries`. Nothing writes them there now, so
    this runs once and then finds nothing for the rest of the database's life.
    """
    cols = [r["name"] for r in conn.execute("PRAGMA table_info(entries)")]
    if "visibility" not in cols:
        return 0
    # A partial index holding only private rows (none, normally): without it this
    # check read the whole entries table in every worker at every start (2026-12-10).
    conn.execute("CREATE INDEX IF NOT EXISTS idx_entries_private ON entries(visibility) "
                 "WHERE visibility='private'")
    rows = conn.execute(
        "SELECT * FROM entries WHERE visibility='private'").fetchall()
    for r in rows:
        add_private_entry(conn, r["owner_domain"] or "", row_to_entry(r))
        conn.execute("DELETE FROM entries WHERE key=?", (r["key"],))
        _fts_delete_key(conn, r["key"])
    if rows:
        conn.commit()
    return len(rows)


def _add_column(conn: sqlite3.Connection, sql: str) -> None:
    """ALTER TABLE ... ADD COLUMN, safe when several processes migrate at once.

    Every worker runs this at startup. Checking for a column and then adding it is
    a race: on 2026-09-14 four workers all saw a new column missing, the first
    added it, and the others failed with "duplicate column name" and exited, which
    rolled the deploy back. Staging ran one worker and could not see it. Losing the
    race means the column exists, which is exactly the outcome wanted.
    """
    try:
        conn.execute(sql)
    except sqlite3.OperationalError as e:
        if "duplicate column name" not in str(e).lower():
            raise


def _migrate(conn: sqlite3.Connection) -> None:
    """Bring an existing database up to the current shape.

    Two kinds of change. New `entries` columns are added by inspection. The FTS
    table is different: adding an indexed column changes its arity, and FTS5
    cannot alter one in place, so it is dropped and rebuilt from `entries`,
    which is safe because every byte in it is derived data.
    """
    cs = {r["name"] for r in conn.execute("PRAGMA table_info(crawl_seen)")}
    if cs and "manifest_path" not in cs:
        _add_column(conn, "ALTER TABLE crawl_seen ADD COLUMN manifest_path TEXT")

    ad = {r["name"] for r in conn.execute("PRAGMA table_info(adoption)")}
    if ad and "path" not in ad:
        _add_column(conn, "ALTER TABLE adoption ADD COLUMN path TEXT")

    # Our own probes were being reported to publishers as demand.
    sc = {r["name"] for r in conn.execute("PRAGMA table_info(searches)")}
    if sc and "probe" not in sc:
        _add_column(conn, "ALTER TABLE searches ADD COLUMN probe INTEGER NOT NULL DEFAULT 0")

    # Access tiers. Every existing key was issued to a verified domain.
    ak = {r["name"] for r in conn.execute("PRAGMA table_info(api_keys)")}
    if ak and "tier" not in ak:
        _add_column(conn, "ALTER TABLE api_keys ADD COLUMN tier TEXT NOT NULL DEFAULT 'verified'")

    have = {r["name"] for r in conn.execute("PRAGMA table_info(entries)")}
    for col, decl in _ADD_COLUMNS.items():
        if col not in have:
            _add_column(conn, f"ALTER TABLE entries ADD COLUMN {col} {decl}")
    # Indexed here, not in _SCHEMA: on a fresh database the column only exists from this point.
    conn.execute("CREATE INDEX IF NOT EXISTS idx_entries_owner_domain ON entries(owner_domain)")
    # key -> entries_fts rowid. entries_fts keeps `key` UNINDEXED, so a delete by key read
    # the whole FTS table under the write lock (0.2 s warm, minutes on a busy disk), once
    # per changed entry: hours-long ingests and a crawl that locked out every other writer
    # (2026-12-12). The map is filled once by scripts/build_fts_map.py, which then sets
    # `fts_map_complete`; until that flag is set a miss still falls back to the old scan.
    conn.execute("CREATE TABLE IF NOT EXISTS entries_fts_map(key TEXT PRIMARY KEY, rid INTEGER NOT NULL)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_fts_map_rid ON entries_fts_map(rid, key)")
    conn.execute("CREATE TABLE IF NOT EXISTS store_flags(name TEXT PRIMARY KEY, value TEXT)")

    cols = [r["name"] for r in conn.execute("PRAGMA table_info(entries_fts)")]
    if "tool_text" not in cols:
        conn.execute("DROP TABLE IF EXISTS entries_fts")
        conn.executescript(_SCHEMA)
        rebuild_fts(conn)


def rebuild_fts(conn: sqlite3.Connection) -> int:
    """Reindex every entry. Used after a schema change to entries_fts."""
    conn.execute("DELETE FROM entries_fts")
    try:
        conn.execute("DELETE FROM entries_fts_map")
    except sqlite3.OperationalError:
        pass
    n = 0
    for r in conn.execute("SELECT key FROM entries").fetchall():
        _reindex(conn, r["key"])
        n += 1
        if n % 2000 == 0:
            conn.commit()
    conn.commit()
    return n


def _s(v: Any) -> str | None:
    """Coerce any manifest value to something SQLite can bind.

    Publishers write what they like. A field the specification describes as a
    string arrives as an object, a number, or a list, and an unbindable type
    raises mid-transaction and kills the batch. Nothing about third-party input
    is guaranteed, so nothing is trusted.
    """
    if v is None or isinstance(v, str):
        return v or None
    if isinstance(v, (int, float, bool)):
        return str(v)
    if isinstance(v, dict):
        # the common shape: {"id": "did:web:..."} or {"value": "..."}
        for k in ("identity", "id", "value", "did", "uri", "url"):
            got = v.get(k)
            if isinstance(got, str) and got:
                return got
        return json.dumps(v, ensure_ascii=False)[:300]
    if isinstance(v, (list, tuple)):
        return _s(v[0]) if v else None
    return str(v)[:300]


def _jlist(v: Any) -> str:
    if v is None: return "[]"
    if isinstance(v, str): v = [v]
    return json.dumps([str(x) for x in v if x is not None][:40], ensure_ascii=False)


# The key a synthesiser writes its queries under. Leading underscore: it is ours,
# never part of a manifest, and `_qlist` is the only thing that reads it.
INFERRED_KEY = "_inferredQueries"

# The slot a migrated row's queries sit in until every source that carries the
# row has restated its own. See `rq_merge`.
LEGACY = "legacy"


def _qlist(v) -> list[str]:
    if not isinstance(v, list):
        return []
    return [s for s in dict.fromkeys(str(q).strip() for q in v) if s]


def _slots_of(row, srcs: set[str]) -> dict:
    """The provenance map of an existing row. A row written before the split has
    none yet; its union is kept, as inferred, until its sources restate it, so a
    missing migration can under-claim what a publisher wrote but never over-claim."""
    try:
        slots = json.loads(row["rq_sources"]) if row["rq_sources"] else None
    except Exception:
        slots = None
    if isinstance(slots, dict):
        return slots
    return {LEGACY: {"d": [], "i": _qlist(json.loads(row["rep_queries"] or "[]"))}}


def rq_merge(slots: dict, source: str, e: dict) -> dict:
    """Replace `source`'s own slot with what this write states.

    Replace, not union: a publisher who deletes a query from their manifest must
    stop being matched on it. A write that states nothing does not clear the
    slot, because most sources never state queries at all, and a registry that
    omits the field on one harvest has not retracted it.

    The legacy slot is dropped once every source carrying the entry has written
    its own, since by then everything it held has been restated with provenance
    or has been withdrawn."""
    d = _qlist(e.get("representativeQueries"))
    i = [q for q in _qlist(e.get(INFERRED_KEY)) if q not in d]
    out = dict(slots)
    if d or i:
        out[source] = {"d": d, "i": i}
    else:
        # Record that this source has spoken since the split, without clearing
        # anything it said before; that is what lets the legacy slot retire.
        out.setdefault(source, {"d": [], "i": []})
    return out


def rq_prune_legacy(slots: dict, srcs: set[str]) -> dict:
    if LEGACY in slots and srcs and srcs <= (set(slots) - {LEGACY}):
        return {k: v for k, v in slots.items() if k != LEGACY}
    return slots


def rq_derive(slots: dict) -> tuple[list[str], list[str]]:
    """(everything, for matching; the publisher's words only, for claims)."""
    decl: list[str] = []
    for v in slots.values():
        decl += [q for q in v.get("d", []) if q not in decl]
    allq = list(decl)
    for v in slots.values():
        allq += [q for q in v.get("i", []) if q not in allq]
    return allq, decl


def remove_entries(conn: sqlite3.Connection, keys) -> int:
    """Take entries out of the public index with everything keyed by them. Caller commits.

    entries_fts keeps the key in an UNINDEXED column, so `DELETE ... WHERE key=?` scans the
    whole FTS table once per key. Here the scan runs once for the batch, before the first
    write (so no write lock is held while it reads), and every delete goes by rowid or index."""
    keys = list(dict.fromkeys(keys))
    if not keys:
        return 0
    want = set(keys)
    if _fts_map_complete(conn):
        fts_rows = [r[0] for k in keys
                    for r in conn.execute("SELECT rid FROM entries_fts_map WHERE key=?", (k,))]
    else:
        fts_rows = [r[0] for r in conn.execute("SELECT rowid, key FROM entries_fts") if r[1] in want]
    tool_ids = []
    for k in keys:
        tool_ids += [r[0] for r in conn.execute("SELECT id FROM tools WHERE entry_key=?", (k,))]
    conn.executemany("DELETE FROM tools_fts WHERE rowid=?", [(i,) for i in tool_ids])
    conn.executemany("DELETE FROM entries_fts WHERE rowid=?", [(i,) for i in fts_rows])
    removed = 0
    for k in keys:
        conn.execute("DELETE FROM tools WHERE entry_key=?", (k,))
        conn.execute("DELETE FROM vectors WHERE key=?", (k,))
        conn.execute("DELETE FROM tool_vectors WHERE key=?", (k,))
        conn.execute("DELETE FROM observations WHERE entry_key=?", (k,))
        try:
            conn.execute("DELETE FROM entries_fts_map WHERE key=?", (k,))
        except sqlite3.OperationalError:
            pass
        removed += conn.execute("DELETE FROM entries WHERE key=?", (k,)).rowcount
    return removed


def remove_entry(conn: sqlite3.Connection, key: str) -> bool:
    """One entry; for more than one use remove_entries (one FTS scan per call). Caller commits."""
    return remove_entries(conn, [key]) > 0



def trust_contributor(e: dict, publisher: str | None = None) -> str | None:
    """The trust identity an entry declares, read from ARD 1.0 `trustManifests`
    (the publisher manifest first, else the first contributor) or from the
    0.9 singular `trustManifest.identity` that older publishers still serve."""
    tms = e.get("trustManifests")
    if isinstance(tms, list):
        contribs = [_s(t.get("contributor")) for t in tms if isinstance(t, dict) and _s(t.get("contributor"))]
        if contribs:
            pub = (publisher or "").lower()
            for c in contribs:
                if pub and (c.lower() in ("did:web:" + pub, "https://" + pub, "https://" + pub + "/")
                            or c.lower().startswith("spiffe://" + pub + "/")):
                    return c
            return contribs[0]
    tm = e.get("trustManifest")
    return _s(tm.get("identity")) if isinstance(tm, dict) else None


_RFC3339 = re.compile(r"^\d{4}-\d\d-\d\d[Tt]\d\d:\d\d:\d\d(?:\.\d+)?(?:[Zz]|[+-]\d\d:\d\d)$")


def rfc3339(v: Any) -> str | None:
    """The value when it is a date-time with a UTC offset, else None: ARD 1.0
    (4.6) orders versions by nothing looser."""
    return v if isinstance(v, str) and _RFC3339.match(v) else None


def upsert_entry(conn: sqlite3.Connection, e: dict, source: str) -> str:
    """Insert or merge one entry.

    Merging matters: the same MCP server shows up in three registries under
    three different type spellings. We keep one row, union the sources, and
    prefer the richest description we have seen rather than the last one.
    """
    ident_raw = e.get("identifier") or e.get("@id") or e.get("url")
    ident = normalize_identifier(ident_raw) or ident_raw
    from .normalize import embedded_endpoint
    url = e.get("url") or embedded_endpoint(e)
    if not ident and not url:
        return ""
    # Crawler and site-metadata files (llms.txt, sitemaps, ai.txt, feeds) are not agent
    # resources: never indexed, whoever lists them (2026-12-11).
    from .normalize import is_crawler_file
    if is_crawler_file(url, e.get("type") or e.get("mediaType")):
        return ""
    key = dedupe_key(ident, url)
    now = int(time.time())
    fam = media_family(e.get("type") or e.get("mediaType"))
    pub = publisher_of(ident, url)
    trust = trust_contributor(e, pub)

    row = conn.execute("SELECT * FROM entries WHERE key=?", (key,)).fetchone()
    if row:
        srcs = set(json.loads(row["sources"] or "[]")); srcs.add(source)
        # Keep whichever description is more informative.
        desc = _s(e.get("description")) or ""
        if len(desc) <= len(row["description"] or ""):
            desc = row["description"]
        slots = rq_prune_legacy(rq_merge(_slots_of(row, srcs), source, e), srcs)
        rq, rq_decl = rq_derive(slots)
        tags = json.loads(row["tags"] or "[]")
        for t in (e.get("tags") or []):
            if t not in tags: tags.append(str(t))
        caps = json.loads(row["capabilities"] or "[]")
        for c_ in (e.get("capabilities") or []):
            if c_ not in caps: caps.append(str(c_))
        # The row this upsert would write, column for column, with the same
        # COALESCE/NULLIF semantics as the UPDATE below. When it equals what is
        # stored, nothing about the entry changed: record the sighting and stop.
        # Rewriting an unchanged row and its full-text document on every
        # re-sighting is what made a six-hourly registry walk take 2.5 hours under
        # the index lock (16 s per page of 100, against 0.6 s of network).
        new = {
            "display_name": _s(e.get("displayName")) or row["display_name"],
            "description": _s(desc) or "",
            "type_raw": _s(e.get("type") or e.get("mediaType")) or row["type_raw"],
            "type_family": fam,
            "url": _s(url) or row["url"],
            "publisher": pub if pub is not None else row["publisher"],
            "tags": json.dumps(tags), "capabilities": json.dumps(caps),
            "rep_queries": json.dumps(rq), "rq_sources": json.dumps(slots),
            "rep_queries_declared": json.dumps(rq_decl),
            "trust_identity": trust if trust is not None else row["trust_identity"],
            "version": _s(e.get("version")) or row["version"],
            "entry_updated": rfc3339(e.get("updatedAt")) or row["entry_updated"],
            "sources": json.dumps(sorted(srcs)),
        }
        changed = any(new[k] != row[k] for k in new)
        declared = payments.from_entry(e)
        pay_changed = bool(declared) and _json_or_none(row["pay_declared"]) != declared
        if not changed and not pay_changed:
            conn.execute("UPDATE entries SET seen_at=? WHERE key=?", (now, key))
            return key
        conn.execute("""UPDATE entries SET display_name=COALESCE(NULLIF(?,''),display_name),
            description=?, type_raw=COALESCE(NULLIF(?,''),type_raw), type_family=?,
            url=COALESCE(NULLIF(?,''),url), publisher=COALESCE(?,publisher),
            tags=?, capabilities=?, rep_queries=?, rq_sources=?, rep_queries_declared=?,
            trust_identity=COALESCE(?,trust_identity),
            version=COALESCE(NULLIF(?,''),version), entry_updated=?, sources=?, updated_at=?, seen_at=?
            WHERE key=?""",
            (_s(e.get("displayName")) or "", _s(desc) or "", _s(e.get("type") or e.get("mediaType")) or "",
             fam, _s(url) or "", pub, json.dumps(tags), json.dumps(caps), json.dumps(rq),
             json.dumps(slots), json.dumps(rq_decl),
             trust, _s(e.get("version")) or "", new["entry_updated"], json.dumps(sorted(srcs)), now, now, key))
        if pay_changed:
            set_payment(conn, key, declared=declared)
        if changed:
            _reindex(conn, key)
        return key
    else:
        slots = rq_merge({}, source, e)
        rq, rq_decl = rq_derive(slots)
        conn.execute("""INSERT INTO entries(key,identifier,identifier_raw,display_name,description,
            type_raw,type_family,url,publisher,tags,capabilities,rep_queries,rq_sources,
            rep_queries_declared,trust_identity,version,entry_updated,sources,first_seen,updated_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (key, _s(ident or url), _s(ident_raw), _s(e.get("displayName")) or "",
             _s(e.get("description")) or "",
             _s(e.get("type") or e.get("mediaType")) or "", fam, _s(url) or "", pub,
             _jlist(e.get("tags")), _jlist(e.get("capabilities")), json.dumps(rq),
             json.dumps(slots), json.dumps(rq_decl),
             trust, _s(e.get("version")) or "", rfc3339(e.get("updatedAt")), json.dumps([source]), now, now))
    conn.execute("UPDATE entries SET seen_at=? WHERE key=?", (now, key))
    declared = payments.from_entry(e)
    if declared:
        set_payment(conn, key, declared=declared)
    _reindex(conn, key)
    return key


def _json_or_none(raw):
    try:
        return json.loads(raw) if raw else None
    except Exception:
        return None


_KEEP = object()


def set_payment(conn: sqlite3.Connection, key: str, declared: Any = _KEEP,
                live: Any = _KEEP) -> None:
    """Record declared or live payment terms and refresh the derived columns.

    The two sources are stored apart so neither silently overwrites the other: a
    manifest that states $0.01 and an endpoint whose 402 asks $0.05 are both
    kept, and the combined view says which price came from where.
    """
    row = conn.execute("SELECT pay_declared, pay_live FROM entries WHERE key=?",
                       (key,)).fetchone()
    if row is None:
        return

    def load(raw):
        try:
            return json.loads(raw) if raw else None
        except Exception:
            return None
    d = load(row["pay_declared"]) if declared is _KEEP else (declared or None)
    l = load(row["pay_live"]) if live is _KEEP else (live or None)
    m = payments.merge(d, l)
    protos, price, nets = payments.columns(m)
    conn.execute("""UPDATE entries SET pay_declared=?, pay_live=?, pay_terms=?,
                           pay_protocols=?, pay_price=?, pay_networks=? WHERE key=?""",
                 (json.dumps(d) if d else None, json.dumps(l) if l else None,
                  json.dumps(m) if m else None, protos, price, nets, key))


def mark_payment_live(conn: sqlite3.Connection, key: str, terms: dict | None,
                      clear: bool = False) -> None:
    """What the endpoint's own 402 said. `clear` when it answered without one."""
    if terms:
        t = dict(terms)
        t["checked"] = int(time.time())
        set_payment(conn, key, live=t)
    elif clear:
        row = conn.execute("SELECT pay_live FROM entries WHERE key=?", (key,)).fetchone()
        if row is not None and row["pay_live"]:
            set_payment(conn, key, live=None)


def compute_payment_counts(conn: sqlite3.Connection) -> dict:
    """How much of the index states a price, and how much a live 402 confirmed."""
    q = lambda s: conn.execute(s).fetchone()[0]
    by_protocol: dict[str, int] = {}
    by_network: dict[str, int] = {}
    prices: list[float] = []
    for r in conn.execute("""SELECT pay_protocols, pay_networks, pay_price FROM entries
                             WHERE pay_protocols IS NOT NULL"""):
        for p in (r["pay_protocols"] or "").split(","):
            if p:
                by_protocol[p] = by_protocol.get(p, 0) + 1
        for n in (r["pay_networks"] or "").split(","):
            if n:
                by_network[n] = by_network.get(n, 0) + 1
        if r["pay_price"] is not None:
            prices.append(float(r["pay_price"]))
    prices.sort()
    return {
        "payable": q("SELECT COUNT(*) FROM entries WHERE pay_protocols IS NOT NULL"),
        "confirmed_live": q("SELECT COUNT(*) FROM entries WHERE pay_live IS NOT NULL"),
        "declared": q("SELECT COUNT(*) FROM entries WHERE pay_declared IS NOT NULL"),
        "priced": len(prices),
        "median_price_usd": prices[len(prices) // 2] if prices else None,
        "by_protocol": dict(sorted(by_protocol.items(), key=lambda kv: -kv[1])),
        "by_network": dict(sorted(by_network.items(), key=lambda kv: -kv[1])[:12]),
        "note": ("terms come from a publisher's manifest (declared) or from the endpoint's "
                 "own 402 answer (confirmed_live); they filter results and never change a score"),
    }


def build_fts_map(conn: sqlite3.Connection) -> dict:
    """Fill entries_fts_map and mark it complete. Idempotent; safe to rerun.

    The keys are read from FTS5's own content table (`entries_fts_content`, column c0
    = key), which reads the first column only and never the long text behind it:
    ~5 s for 242k rows, where the same read through `entries_fts` held a write lock
    for over ten minutes on 2026-12-12. That read runs with no lock; the write
    transaction then only inserts, catches up rows written since the read (by rowid
    range), drops map rows whose FTS row is gone, and checks the counts.
    Run it after every process that writes entries_fts runs code that maintains the map."""
    conn.execute("CREATE TABLE IF NOT EXISTS entries_fts_map(key TEXT PRIMARY KEY, rid INTEGER NOT NULL)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_fts_map_rid ON entries_fts_map(rid, key)")
    conn.execute("CREATE TABLE IF NOT EXISTS store_flags(name TEXT PRIMARY KEY, value TEXT)")
    conn.commit()
    rows = conn.execute("SELECT id, c0 FROM entries_fts_content").fetchall()
    conn.commit()                                   # end the read snapshot before writing
    top = max((r[0] for r in rows), default=0)
    by_key: dict[str, int] = {}
    dups = []
    for rid, key in rows:
        if key in by_key:
            dups.append(min(rid, by_key[key]))
            by_key[key] = max(rid, by_key[key])
        else:
            by_key[key] = rid
    conn.execute("BEGIN IMMEDIATE")
    try:
        for rid in dups:                            # none today; keep a key's newest row
            conn.execute("DELETE FROM entries_fts WHERE rowid=?", (rid,))
        conn.execute("DELETE FROM entries_fts_map")
        conn.executemany("INSERT OR REPLACE INTO entries_fts_map(key, rid) VALUES(?,?)",
                         [(k, r) for k, r in by_key.items()])
        late = conn.execute("SELECT id, c0 FROM entries_fts_content WHERE id > ? ORDER BY id",
                            (top,)).fetchall()
        conn.executemany("INSERT OR REPLACE INTO entries_fts_map(key, rid) VALUES(?,?)",
                         [(k, r) for r, k in late])
        conn.execute("""DELETE FROM entries_fts_map WHERE NOT EXISTS
                        (SELECT 1 FROM entries_fts_content c WHERE c.id = entries_fts_map.rid)""")
        n_fts = conn.execute("SELECT COUNT(*) FROM entries_fts_content").fetchone()[0]
        n_map = conn.execute("SELECT COUNT(*) FROM entries_fts_map").fetchone()[0]
        if n_fts != n_map:
            raise RuntimeError(f"map {n_map} != fts {n_fts}; rerun")
        conn.execute("INSERT OR REPLACE INTO store_flags(name, value) VALUES('fts_map_complete', ?)",
                     (str(int(time.time())),))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return {"fts_rows": n_fts, "mapped": n_map, "duplicates_removed": len(dups),
            "caught_up": len(late)}


def _fts_map_complete(conn: sqlite3.Connection) -> bool:
    try:
        return conn.execute("SELECT 1 FROM store_flags WHERE name='fts_map_complete'").fetchone() is not None
    except sqlite3.OperationalError:
        return False


def _fts_delete_key(conn: sqlite3.Connection, key: str) -> None:
    """Delete an entry's FTS row by rowid through entries_fts_map. Before the map is
    complete, a miss falls back to the full-table delete by key (correct, slow)."""
    try:
        r = conn.execute("SELECT rid FROM entries_fts_map WHERE key=?", (key,)).fetchone()
    except sqlite3.OperationalError:
        r = None
    if r:
        conn.execute("DELETE FROM entries_fts WHERE rowid=?", (r[0],))
        conn.execute("DELETE FROM entries_fts_map WHERE key=?", (key,))
    elif not _fts_map_complete(conn):
        conn.execute("DELETE FROM entries_fts WHERE key=?", (key,))


def _reindex(conn: sqlite3.Connection, key: str) -> None:
    r = conn.execute("""SELECT key,display_name,description,rep_queries,tags,capabilities
                        FROM entries WHERE key=?""", (key,)).fetchone()
    if not r: return
    def flat(js: str) -> str:
        try: return " ".join(json.loads(js or "[]"))
        except Exception: return ""
    # The verified tool surface, folded into the entry's own document so a
    # server-level query matches on what the server can actually do.
    tt = conn.execute(
        """SELECT GROUP_CONCAT(name || ' ' || COALESCE(title,'') || ' '
                               || COALESCE(description,''), ' ')
           FROM tools WHERE entry_key=?""", (key,)).fetchone()[0] or ""
    # And what each tool accepts. A description can be one word; the schema
    # names `to_phone_number` and `message_body`, which is what the tool does.
    tt = tt + " " + schema_terms(conn, key)
    _fts_delete_key(conn, key)
    cur = conn.execute("""INSERT INTO entries_fts(key,display_name,description,rep_queries,
                                            tags,capabilities,tool_text)
                    VALUES(?,?,?,?,?,?,?)""",
                 (r["key"], r["display_name"] or "", r["description"] or "",
                  flat(r["rep_queries"]), flat(r["tags"]), flat(r["capabilities"]),
                  tt[:20000]))
    try:
        conn.execute("INSERT OR REPLACE INTO entries_fts_map(key, rid) VALUES(?,?)", (key, cur.lastrowid))
    except sqlite3.OperationalError:
        pass  # map table absent (a database not yet migrated); the scan fallback still holds


def schema_terms(conn: sqlite3.Connection, entry_key: str,
                 per_tool: int = 24, total_cap: int = 6000) -> str:
    """Parameter names and descriptions from every tool's input schema.

    Names are split on `_`, `-` and camelCase so `toPhoneNumber` indexes as
    "to phone number". Bounded twice: a per-tool property cap so one
    kitchen-sink tool does not dominate, and a total cap so the FTS document
    stays a document. Malformed schemas are skipped, not fatal: they are third
    parties' JSON.
    """
    import re as _re
    out: list[str] = []
    size = 0
    for (raw,) in conn.execute(
            "SELECT input_schema FROM tools WHERE entry_key=? AND input_schema IS NOT NULL",
            (entry_key,)):
        try:
            sch = json.loads(raw)
        except Exception:
            continue
        props = sch.get("properties") if isinstance(sch, dict) else None
        if not isinstance(props, dict):
            continue
        n = 0
        for name, spec in props.items():
            if n >= per_tool:
                break
            words = _re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", str(name))
            words = _re.sub(r"[_\-.]+", " ", words).lower()
            desc = ""
            if isinstance(spec, dict):
                d = spec.get("description")
                if isinstance(d, str):
                    desc = d[:160]
            piece = (words + " " + desc).strip()
            if not piece:
                continue
            size += len(piece) + 1
            if size > total_cap:
                return " ".join(out)
            out.append(piece)
            n += 1
    return " ".join(out)


def replace_tools(conn: sqlite3.Connection, entry_key: str,
                  tools: list[dict]) -> int:
    """Record the tools an endpoint actually exposed, replacing what we had.

    Replacement rather than merge is deliberate: a tool that has disappeared
    from `tools/list` is gone, and keeping it would recreate exactly the stale
    catalogue problem this whole feature exists to fix.
    """
    now = int(time.time())
    old = [r["id"] for r in conn.execute(
        "SELECT id FROM tools WHERE entry_key=?", (entry_key,))]
    if old:
        # rowid == tool_id since 2026-12-10 (scripts/migrate_tools_fts_rowid.py): a delete
        # by the UNINDEXED tool_id column read the whole 96k-row FTS table once per tool.
        conn.executemany("DELETE FROM tools_fts WHERE rowid=?", [(i,) for i in old])
    conn.execute("DELETE FROM tools WHERE entry_key=?", (entry_key,))
    n = 0
    for t in tools:
        name = _s(t.get("name"))
        if not name:
            continue
        schema = t.get("inputSchema") or t.get("input_schema")
        cur = conn.execute(
            """INSERT OR IGNORE INTO tools(entry_key,name,title,description,
                                           input_schema,checked)
               VALUES(?,?,?,?,?,?)""",
            (entry_key, name[:200], _s(t.get("title")),
             _s(t.get("description")),
             json.dumps(schema, ensure_ascii=False)[:_SCHEMA_MAX] if schema else None, now))
        if cur.rowcount:
            conn.execute("""INSERT INTO tools_fts(rowid,tool_id,entry_key,name,title,description)
                            VALUES(?,?,?,?,?,?)""",
                         (cur.lastrowid, cur.lastrowid, entry_key, name[:200],
                          _s(t.get("title")) or "", _s(t.get("description")) or ""))
            n += 1
    _reindex(conn, entry_key)
    return n


def mark_introspection(conn: sqlite3.Connection, key: str, status: str,
                       n_tools: int, auth: bool, server_name: str | None) -> None:
    prev = conn.execute("SELECT mcp_status, mcp_tools FROM entries WHERE key=?",
                        (key,)).fetchone()
    now = int(time.time())
    conn.execute("""UPDATE entries SET mcp_checked=?, mcp_tools=?, mcp_auth=?,
                                       mcp_server_name=?, mcp_status=?
                    WHERE key=?""",
                 (now, n_tools, 1 if auth else 0, _s(server_name), status, key))
    # A changed tool count is the interesting event: a server that gained or
    # lost capability, or drifted from what it advertises.
    if (prev is None or prev["mcp_status"] is None
            or prev["mcp_status"] != status or (prev["mcp_tools"] or 0) != n_tools):
        conn.execute("""INSERT INTO observations(entry_key,ts,kind,tools,auth,detail)
                        VALUES(?,?,'introspect',?,?,?)""",
                     (key, now, n_tools, 1 if auth else 0, status))


# The first search recorded with a working probe flag. Everything earlier is
# unattributable: the flag existed but the benchmark and the rank sweep did not
# set it, so "unflagged" did not mean "a stranger asked".
PROBE_FLAG_SINCE = 1788551653          # 2026-09-04 17:54 UTC


def demand_for(conn: sqlite3.Connection, host: str, days: int = 30,
               limit: int = 25, include_probe: bool = False) -> dict:
    """What agents asked that returned this publisher's resources.

    The question a publisher actually has is not "am I listed" but "did anyone
    come looking, and for what". We can answer it because every search records
    which entries it returned and at what rank, and we can answer it without
    tracking anyone: the query text is a product signal, the person who typed it
    is not our business, so no client identifier is stored to aggregate.
    """
    since = int(time.time()) - days * 86400
    # Before this instant nothing marked itself, so a row from before it may be
    # a real agent or may be our benchmark, and we cannot tell which. Serving it
    # as demand would be inventing the one number this product refuses to
    # invent, so it is excluded and counted separately under its own name.
    since = max(since, PROBE_FLAG_SINCE)
    host = host.lower().strip()
    keys = [r["key"] for r in conn.execute(
        "SELECT key FROM entries WHERE lower(publisher)=?", (host,))]
    # A publisher looks themselves up by domain, but the publisher string is
    # often something else: the MCP Registry namespaces are reverse-DNS
    # (`ai.filegraph` for filegraph.ai), and a resource on api.example.com is
    # attributed to example.com. Asking for your own domain and being told
    # "no report" was the first thing a real publisher would have hit. So the
    # lookup also accepts the reversed two-label form and any entry whose
    # endpoint lives on that host, which is the same matching /audit uses.
    parts = host.split(".")
    if len(parts) == 2:
        keys += [r["key"] for r in conn.execute(
            "SELECT key FROM entries WHERE lower(publisher)=?",
            (".".join(reversed(parts)),))]
    keys += [r["key"] for r in conn.execute(
        "SELECT key FROM entries WHERE url LIKE ? OR url LIKE ?",
        (f"%//{host}/%", f"%//{host}"))]
    keys = list(dict.fromkeys(keys))
    if not keys:
        return {"domain": host, "indexed": 0, "impressions": 0, "queries": [],
                "resources": [], "days": days}
    marks = ",".join("?" * len(keys))
    # Our own probes are not a publisher's demand. They stay in the table, so
    # the suite can prove impressions are written, and are excluded here.
    probe_sql = "" if include_probe else " AND COALESCE(s.probe, 0) = 0"
    total = conn.execute(
        f"""SELECT COUNT(*) FROM impressions i JOIN searches s ON s.id = i.search_id
            WHERE i.ts>=? AND i.entry_key IN ({marks}){probe_sql}""",
        [since] + keys).fetchone()[0]
    queries = [{"query": r["q"], "times": r["n"], "best_rank": r["best"],
                "avg_rank": round(r["avg_r"], 1)}
               for r in conn.execute(
        f"""SELECT s.q, COUNT(*) n, MIN(i.rank) best, AVG(i.rank) avg_r
            FROM impressions i JOIN searches s ON s.id = i.search_id
            WHERE i.ts>=? AND i.entry_key IN ({marks}){probe_sql}
            GROUP BY s.q ORDER BY n DESC, best ASC LIMIT ?""",
        [since] + keys + [limit])]
    resources = [{"name": r["display_name"] or r["identifier"],
                  "identifier": r["identifier"], "impressions": r["n"],
                  "best_rank": r["best"]}
                 for r in conn.execute(
        f"""SELECT e.display_name, e.identifier, COUNT(*) n, MIN(i.rank) best
            FROM impressions i JOIN entries e ON e.key = i.entry_key
            JOIN searches s ON s.id = i.search_id
            WHERE i.ts>=? AND i.entry_key IN ({marks}){probe_sql}
            GROUP BY e.key ORDER BY n DESC LIMIT ?""", [since] + keys + [limit])]
    return {"domain": host, "indexed": len(keys), "impressions": total,
            "distinct_queries": len(queries), "queries": queries,
            "resources": resources, "days": days}


def compute_history_counts(conn: sqlite3.Connection) -> dict:
    """Size of the accumulating record. Surfaced so it cannot rot unnoticed."""
    q = lambda s: conn.execute(s).fetchone()
    o = q("SELECT COUNT(*), MIN(ts), MAX(ts) FROM observations")
    i = q("SELECT COUNT(*) FROM impressions")
    return {"observations": o[0] or 0, "since": o[1], "latest": o[2],
            "impressions": i[0] or 0}


def compute_tool_counts(conn: sqlite3.Connection) -> dict:
    q = lambda s: conn.execute(s).fetchone()[0]
    return {
        "tools":             q("SELECT COUNT(*) FROM tools"),
        "servers_with_tools": q("SELECT COUNT(DISTINCT entry_key) FROM tools"),
        "introspected":      q("SELECT COUNT(*) FROM entries WHERE mcp_checked IS NOT NULL"),
        "auth_required":     q("SELECT COUNT(*) FROM entries WHERE mcp_auth=1"),
        "by_status":         {r["mcp_status"]: r["n"] for r in conn.execute(
            "SELECT mcp_status, COUNT(*) n FROM entries WHERE mcp_status IS NOT NULL "
            "GROUP BY mcp_status ORDER BY n DESC")},
    }


def mark_liveness(conn: sqlite3.Connection, key: str, alive: bool,
                  status: int | None, ms: int | None) -> None:
    prev = conn.execute("SELECT live FROM entries WHERE key=?", (key,)).fetchone()
    now = int(time.time())
    # Two records of the same probe, because they answer different questions.
    # The counters below give the RATE (how often does this answer); the
    # transition row below that gives the TIMELINE (when did it change). Storing
    # only transitions, which is what this did until now, makes uptime
    # uncomputable: a stable endpoint and a never-re-probed one look identical.
    conn.execute("""UPDATE entries SET live=?, live_status=?, live_ms=?, live_checked=?,
                           probe_n = COALESCE(probe_n,0) + 1,
                           probe_ok = COALESCE(probe_ok,0) + ?,
                           probe_first = COALESCE(probe_first, ?),
                           probe_ms_sum = COALESCE(probe_ms_sum,0) + ?
                    WHERE key=?""",
                 (1 if alive else 0, status, ms, now,
                  1 if alive else 0, now, (ms or 0) if alive else 0, key))
    # Record the transition, not the sample. First observation always counts.
    if prev is None or prev["live"] is None or prev["live"] != (1 if alive else 0):
        conn.execute("""INSERT INTO observations(entry_key,ts,kind,live,status,ms)
                        VALUES(?,?,'liveness',?,?,?)""",
                     (key, now, 1 if alive else 0, status, ms))


def compute_counts(conn: sqlite3.Connection) -> dict:
    q = lambda s, *a: conn.execute(s, a).fetchone()[0]
    return {
        "entries":    q("SELECT COUNT(*) FROM entries"),
        "publishers": q("SELECT COUNT(DISTINCT publisher) FROM entries WHERE publisher IS NOT NULL"),
        "live":       q("SELECT COUNT(*) FROM entries WHERE live=1"),
        "dead":       q("SELECT COUNT(*) FROM entries WHERE live=0"),
        "unprobed":   q("SELECT COUNT(*) FROM entries WHERE live IS NULL"),
        "families":   {r["type_family"]: r["n"] for r in conn.execute(
            "SELECT type_family, COUNT(*) n FROM entries GROUP BY type_family ORDER BY n DESC")},
        "sources":    _source_counts(conn),
    }


def _source_counts(conn: sqlite3.Connection) -> dict:
    out: dict[str, int] = {}
    for r in conn.execute("SELECT sources FROM entries"):
        for s in json.loads(r["sources"] or "[]"):
            out[s] = out.get(s, 0) + 1
    return dict(sorted(out.items(), key=lambda kv: -kv[1]))


def _label(identifier: str | None, url: str | None) -> str | None:
    """A readable name for an entry whose publisher gave none.

    The specification requires only `identifier` on an entry, so plenty of real
    manifests omit displayName. Returning null for those makes a listing read as
    a column of nulls, when the URN's last segment is a perfectly good label.
    """
    ident = str(identifier or "")
    if ident.startswith("urn:"):
        leaf = ident.rstrip(":").split(":")[-1]
        if leaf:
            return leaf.replace("-", " ").replace("_", " ").strip() or ident
    if url:
        return str(url).replace("https://", "").replace("http://", "").split("/")[0]
    return ident or None


def _declared(r) -> list[str]:
    """rep_queries_declared, tolerating a row selected without that column."""
    try:
        return json.loads(r["rep_queries_declared"] or "[]")
    except (IndexError, KeyError):
        return []
    except Exception:
        return []


def row_to_entry(r: sqlite3.Row) -> dict:
    """The public shape. `identifier` is the only term the spec requires."""
    j = lambda s: json.loads(s or "[]")
    out = {
        "identifier": r["identifier"],
        "displayName": r["display_name"] or _label(r["identifier"], r["url"]),
        "type": r["type_raw"] or None,
        "url": r["url"] or None,
        "description": r["description"] or None,
        "tags": j(r["tags"]) or None,
        "capabilities": j(r["capabilities"]) or None,
        # The publisher's words only. Queries we synthesised still drive matching
        # (they are in `rep_queries` and the FTS row) but are never presented under
        # a field the spec defines as the publisher's statement.
        "representativeQueries": _declared(r) or None,
    }
    if r["trust_identity"] and re.match(r"^[A-Za-z][A-Za-z0-9+.-]*:\S+$", r["trust_identity"]):
        # ARD 1.0 §4.5: an array of manifests, each attributed to a contributor.
        out["trustManifests"] = [{"contributor": r["trust_identity"]}]
    if r["version"]:
        out["version"] = r["version"]
    if "entry_updated" in r.keys() and r["entry_updated"]:
        out["updatedAt"] = r["entry_updated"]
    out = {k: v for k, v in out.items() if v is not None}
    # Payment terms as JSON-LD extension terms under the `pay:` prefix the
    # specification's worked example uses, bound in the entry's own @context,
    # with where they came from beside them rather than inside them.
    m = payments.row_view(r)
    terms = payments.to_terms(m)
    if terms:
        out = {"@context": {"pay": payments.NS}, **out, **terms}
        out["paymentEvidence"] = payments.evidence(m)
    return out


PRIVATE_QUERY_PLACEHOLDER = "(authenticated search, text not recorded)"
# A caller who sent Sec-GPC or DNT. The search is still counted, so totals stay
# true, but neither its text nor what it returned is kept.
OPTED_OUT_QUERY_PLACEHOLDER = "(opted out, text not recorded)"


_logq: "queue.Queue[tuple]" = queue.Queue(maxsize=50000)
_logthread: threading.Thread | None = None


def _log_writer() -> None:
    """Drain the search log in batches, one transaction per batch.

    Logging used to happen inline: an insert, an impressions insert and a
    commit on every search, on the event loop, with an fsync each. It is
    bookkeeping, and bookkeeping must never sit between a caller and their
    answer. A batch of two hundred searches now costs one commit on a thread
    that nobody is waiting for. A crash loses at most the unflushed batch of
    log rows, which is the right thing to lose.
    """
    c = connect()
    while True:
        first = _logq.get()
        batch = [first]
        try:
            while len(batch) < 200:
                batch.append(_logq.get_nowait())
        except queue.Empty:
            pass
        try:
            for (q, mode, results, ms, federated, ents, withheld, now, probe) in batch:
                text = ({"key": PRIVATE_QUERY_PLACEHOLDER,
                         "opt-out": OPTED_OUT_QUERY_PLACEHOLDER}.get(withheld) or q[:200])
                cur = c.execute("""INSERT INTO searches(q,mode,results,ms,federated,ts,probe)
                                   VALUES(?,?,?,?,?,?,?)""",
                                (text, mode, results, ms, federated, now, 1 if probe else 0))
                if ents and not withheld:
                    c.executemany(
                        """INSERT INTO impressions(search_id,entry_key,rank,score,ts)
                           VALUES(?,?,?,?,?)""",
                        [(cur.lastrowid, k, i, sc, now) for i, (k, sc) in enumerate(ents, start=1)])
            c.commit()
        except Exception:
            try:
                c.rollback()
            except Exception:
                pass
        _maybe_prune(c)


_last_prune = 0.0

# Write-back of entries only an upstream registry returned during a federated
# search. Same pattern as the search log: a bounded queue, one thread, its own
# connection, so a search never waits on an index write.
_absorbq: "queue.Queue[tuple[str, dict]]" = queue.Queue(maxsize=5000)
_absorbthread: threading.Thread | None = None


def absorb(items: list[tuple[str, dict]]) -> None:
    """Queue (upstream id, entry) pairs for indexing under that upstream's id,
    exactly as the scheduled harvest would have indexed them."""
    global _absorbthread
    for it in items:
        try:
            _absorbq.put_nowait(it)
        except queue.Full:
            return
    if _absorbthread is None or not _absorbthread.is_alive():
        _absorbthread = threading.Thread(target=_absorb_writer, name="absorb", daemon=True)
        _absorbthread.start()


def _absorb_writer() -> None:
    c = connect()
    while True:
        batch = [_absorbq.get()]
        try:
            while len(batch) < 100:
                batch.append(_absorbq.get_nowait())
        except queue.Empty:
            pass
        try:
            for uid, e in batch:
                if c.execute("SELECT 1 FROM entries WHERE key=?", (e.get("key"),)).fetchone():
                    continue
                upsert_entry(c, {k: v for k, v in e.items()
                                 if k not in ("key", "source", "type_family")}, uid)
            c.commit()
        except Exception:
            try:
                c.rollback()
            except Exception:
                pass


def _maybe_prune(c: sqlite3.Connection) -> None:
    """Hold the search log to the retention /privacy states, once a day.

    Runs on the log writer's own thread and connection, the one place that
    already writes these tables, so it adds no second writer. Search ids only
    grow, so one cutoff id bounds both tables and each delete is an index
    range, never a scan of the impressions table.
    """
    global _last_prune
    if time.time() - _last_prune < 86400:
        return
    _last_prune = time.time()
    try:
        prune_search_log(c)
    except Exception:
        pass


def prune_search_log(c: sqlite3.Connection, days: int | None = None) -> int:
    """Delete searches and their impressions older than the retention window."""
    cutoff = int(time.time()) - (days if days is not None
                                 else config.SEARCH_LOG_RETENTION_DAYS) * 86400
    top = c.execute("SELECT MAX(id) FROM searches WHERE ts < ?", (cutoff,)).fetchone()[0]
    if top is None:
        return 0
    c.execute("DELETE FROM impressions WHERE search_id <= ?", (top,))
    n = c.execute("DELETE FROM searches WHERE id <= ?", (top,)).rowcount
    c.commit()
    return n


def log_search(conn: sqlite3.Connection, q: str, mode: str, results: int,
               ms: int, federated: int, entries: list[dict] | None = None,
               authenticated: bool = False, probe: bool = False,
               opted_out: bool = False) -> None:
    """Record a query and what it returned, off the request path.

    `conn` is accepted for compatibility and unused: the writer thread holds
    its own connection. See `_log_writer` for why this is not inline, and
    `PRIVATE_QUERY_PLACEHOLDER` for why an authenticated search keeps neither
    its text nor its impressions.
    """
    global _logthread
    ents = [(e.get("_key"), e.get("score")) for e in (entries or [])[:10]
            if e.get("_key") and e.get("visibility") != "private"]
    try:
        withheld = "key" if authenticated else ("opt-out" if opted_out else None)
        _logq.put_nowait((q, mode, results, ms, federated, ents, withheld,
                          int(time.time()), bool(probe)))
    except queue.Full:
        return
    if _logthread is None or not _logthread.is_alive():
        _logthread = threading.Thread(target=_log_writer, name="search-log", daemon=True)
        _logthread.start()


def compute_daily_series(conn: sqlite3.Connection, days: int = 30) -> dict:
    """Per-day counts for the front page sparklines.

    Buckets are filled for every day in the window, including zeros, so a chart
    never implies activity on a day that had none.
    """
    now = int(time.time())
    start = now - days * 86400
    def bucket(sql: str) -> list[int]:
        got = {int(r[0]): int(r[1]) for r in conn.execute(sql, (start,))}
        base = start - (start % 86400)
        return [got.get(base + i * 86400, 0) for i in range(days + 1)]
    return {
        "days": days,
        "indexed":  bucket("SELECT (first_seen/86400)*86400 d, COUNT(*) "
                           "FROM entries WHERE first_seen>=? GROUP BY d"),
        "searches": bucket("SELECT (ts/86400)*86400 d, COUNT(*) "
                           "FROM searches WHERE ts>=? GROUP BY d"),
        "probed":   bucket("SELECT (live_checked/86400)*86400 d, COUNT(*) "
                           "FROM entries WHERE live_checked>=? GROUP BY d"),
    }


def domains_asked(conn) -> int:
    """How many domains we asked for a manifest. A full sweep keeps only the ones that had
    one and leaves the number it asked in `index_stats`, so a share has its true denominator."""
    n = conn.execute("SELECT COUNT(*) FROM crawl_seen").fetchone()[0]
    r = conn.execute("SELECT data FROM index_stats WHERE grp='sweep_asked'").fetchone()
    return max(n, int(json.loads(r[0])["domains"])) if r else n


def compute_manifest_adoption(conn) -> dict:
    """Domains serving a well-known manifest, and the path they serve it at.

    Not the same as `publishers`. A publisher is any domain with an entry, and
    most were indexed from the MCP Registry or an OpenAPI corpus without ever
    publishing a manifest. This counts the ones that actually did, which is the
    only honest measure of adoption, and splits them by path because v0.91
    moved it and most of the ecosystem has not followed.

    Three aggregates over `crawl_seen`, which is small next to `entries`.
    """
    crawled = domains_asked(conn)
    found = conn.execute("SELECT COUNT(*) FROM crawl_seen WHERE status='found'").fetchone()[0]
    by_path = {p: n for p, n in conn.execute(
        "SELECT manifest_path, COUNT(*) FROM crawl_seen "
        "WHERE status='found' AND manifest_path IS NOT NULL GROUP BY 1 ORDER BY 2 DESC")}
    spread = {}
    for band, n in conn.execute(
            "SELECT CASE WHEN entries<=1 THEN '1' WHEN entries<=4 THEN '2-4' "
            "WHEN entries<=19 THEN '5-19' ELSE '20+' END b, COUNT(*) "
            "FROM crawl_seen WHERE status='found' GROUP BY b"):
        spread[band] = n
    # Ranked by what they actually publish, not by what we happen to hold about
    # them: azure.com has 653 entries in the index and no manifest at all.
    top = [{"domain": d, "entries": e, "path": p}
           for d, e, p in conn.execute(
               "SELECT domain, entries, manifest_path FROM crawl_seen "
               "WHERE status='found' AND entries > 0 ORDER BY entries DESC LIMIT 20")]
    return {
        "domains_crawled": crawled,
        "domains_serving_a_manifest": found,
        "top": top,
        "by_path": by_path,
        "entries_per_manifest": spread,
        "what_it_is": ("domains that answered at a well-known path. Much smaller than "
                       "`publishers`: most publishers are indexed from the MCP Registry or "
                       "an OpenAPI corpus and never published a manifest at all."),
    }


def compute_top_publishers(conn: sqlite3.Connection, limit: int = 12) -> list[dict]:
    rows = conn.execute("""
        SELECT publisher,
               COUNT(*) n,
               SUM(CASE WHEN live=1 THEN 1 ELSE 0 END) live,
               MAX(COALESCE(seen_at, updated_at)) seen,
               GROUP_CONCAT(DISTINCT type_family) fams
        FROM entries WHERE publisher IS NOT NULL AND publisher != ''
        GROUP BY publisher ORDER BY n DESC LIMIT ?""", (limit,)).fetchall()
    return [{"publisher": r["publisher"], "entries": r["n"], "live": r["live"],
             "last_seen": r["seen"],
             "kinds": sorted((r["fams"] or "").split(","))[:3]} for r in rows]


def recent_searches(conn: sqlite3.Connection, limit: int = 10) -> list[dict]:
    """Recent activity, without the words anyone typed.

    This used to return `q` verbatim on the public `/stats` endpoint, which
    published every visitor's query to anyone who asked, including the query
    text of an authenticated search against a private registry. The demand
    signal that has actual product value is the scoped one, `/demand?domain=`,
    where a publisher sees the queries that returned *their* resources. A raw
    global feed of what strangers typed added nothing to that and carried the
    whole risk, so it is gone: shape only, no text.
    """
    rows = conn.execute("""SELECT results, ms, ts, mode FROM searches
                           ORDER BY id DESC LIMIT ?""", (limit,)).fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# Private entries
# ---------------------------------------------------------------------------

def _private_key(domain: str, identifier: str) -> str:
    return hashlib.sha1(f"private|{domain}|{identifier}".encode()).hexdigest()


def add_private_entry(conn: sqlite3.Connection, domain: str, e: dict) -> str:
    """Store one internal service for a verified domain."""
    ident = e.get("identifier") or ""
    if not ident:
        return ""
    key = _private_key(domain, ident)
    js = lambda v: json.dumps(v) if v else None
    conn.execute("""INSERT INTO private_entries
          (key,owner_domain,identifier,display_name,description,url,
           type_raw,type_family,tags,capabilities,rep_queries,created)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(key) DO UPDATE SET
          display_name=excluded.display_name, description=excluded.description,
          url=excluded.url, type_raw=excluded.type_raw,
          type_family=excluded.type_family, tags=excluded.tags,
          capabilities=excluded.capabilities, rep_queries=excluded.rep_queries""",
        (key, domain.lower(), ident, e.get("displayName"), e.get("description"),
         e.get("url"), e.get("type"), media_family(e.get("type")),
         js(e.get("tags")), js(e.get("capabilities")), js(e.get("representativeQueries")),
         int(time.time())))
    conn.execute("DELETE FROM private_fts WHERE key=?", (key,))
    conn.execute("""INSERT INTO private_fts(key,display_name,description,rep_queries,tags)
                    VALUES(?,?,?,?,?)""",
                 (key, e.get("displayName") or "", e.get("description") or "",
                  " ".join(e.get("representativeQueries") or []),
                  " ".join(str(t) for t in (e.get("tags") or []))))
    conn.commit()
    return key


def private_count(conn: sqlite3.Connection, domain: str) -> int:
    return conn.execute("SELECT COUNT(*) FROM private_entries WHERE owner_domain=?",
                        (domain.lower(),)).fetchone()[0]


def list_private(conn: sqlite3.Connection, domain: str) -> list[dict]:
    return [private_row_to_entry(r) for r in conn.execute(
        "SELECT * FROM private_entries WHERE owner_domain=? ORDER BY display_name",
        (domain.lower(),))]


def delete_private(conn: sqlite3.Connection, domain: str, identifier: str) -> bool:
    key = _private_key(domain.lower(), identifier)
    cur = conn.execute("DELETE FROM private_entries WHERE key=? AND owner_domain=?",
                       (key, domain.lower()))
    conn.execute("DELETE FROM private_fts WHERE key=?", (key,))
    conn.commit()
    return cur.rowcount > 0


def private_row_to_entry(r: sqlite3.Row) -> dict:
    j = lambda s: json.loads(s or "[]")
    out = {
        "identifier": r["identifier"],
        "displayName": r["display_name"],
        "type": r["type_raw"] or None,
        "url": r["url"] or None,
        "description": r["description"] or None,
        "tags": j(r["tags"]) or None,
        "capabilities": j(r["capabilities"]) or None,
        "representativeQueries": j(r["rep_queries"]) or None,
        "visibility": "private",
    }
    return {k: v for k, v in out.items() if v is not None}


def compute_ard_publisher_counts(conn: sqlite3.Connection) -> dict:
    """The ARD publisher numbers, defined once so surfaces cannot disagree.

    Three surfaces were each computing their own and reporting three different
    figures for what looked like the same thing: `/metrics.json` said 240, the
    `/ard-publishers` page said 201, and the docs said 199. None was wrong. They
    were answering different questions under the same word.

      * `manifest_hosts` counts hosts where we fetched a manifest. That is the
        adoption measurement: how many places on the web serve one.
      * `publishers_indexed` counts publishers we hold entries for whose
        manifest we verified. That is the index measurement, and it is smaller
        because a manifest often lives on one host while the resources it
        declares belong to another: connectors-skills.zapier.com serves a
        manifest whose entries are, correctly, attributed to zapier.com.

    Both are true. Reporting either as "publishers" without saying which is not,
    so callers get both and the names say what they mean.
    """
    hosts = conn.execute(
        "SELECT COUNT(*) FROM crawl_seen WHERE manifest_path IS NOT NULL").fetchone()[0]
    indexed = conn.execute(
        """SELECT COUNT(DISTINCT e.publisher) FROM entries e
           JOIN crawl_seen cs ON cs.domain = lower(e.publisher)
           WHERE cs.manifest_path IS NOT NULL
             AND e.publisher IS NOT NULL AND e.publisher != ''""").fetchone()[0]
    by_path = {r[0]: r[1] for r in conn.execute(
        "SELECT manifest_path, COUNT(*) FROM crawl_seen "
        "WHERE manifest_path IS NOT NULL GROUP BY 1")}
    return {
        "manifest_hosts": hosts,
        "publishers_indexed": indexed,
        "hosts_serving_no_indexed_resource": hosts - indexed,
        "by_path": by_path,
        "domains_crawled": domains_asked(conn),
        "definitions": {
            "manifest_hosts": "hosts where we fetched a manifest that parsed",
            "publishers_indexed": ("publishers we hold entries for whose manifest we "
                                   "verified; smaller than manifest_hosts because a "
                                   "manifest may be served on a different host from the "
                                   "resources it declares"),
        },
    }



# ---------------------------------------------------------------------------
# Materialised statistics. Writers publish, readers read.
#
# Each group is computed by exactly one function, out of the request path, and
# stored in `index_stats`. The public names (`counts`, `tool_counts`, ...) return
# the stored snapshot, so every surface reads the same row and two surfaces can
# no longer disagree about the same number. Measured cost of the computations on
# the production index (2026-11-04): embed 22 s, tools 9 s, series 7 s, counts
# 2.6 s; on a request path under ingest load they took 19-30 s.

SERIES_DAYS = 90        # the widest window /stats accepts; narrower ones are a slice

# Which groups each writer changes, so it refreshes only those. `light` is what
# the 10-minute timer covers: request-side writes (a submission adds entries, a
# search appends impressions) touch nothing else.
STATS_FOR = {
    "all":        None,                     # every group
    "mcp":        ("counts", "composition", "series", "payments"),
    "upstreams":  ("counts", "composition", "series"),
    "glama":      ("counts", "composition", "series"),
    "smithery":   ("counts", "composition", "series"),
    "dockerhub":  ("counts", "composition", "series"),
    "mcpso":      ("counts", "composition", "series"),
    "crawl":      ("counts", "composition", "series", "ard_publishers", "payments",
                   "manifests", "publishers_top"),
    "liveness":   ("counts", "series"),
    "introspect": ("tools", "counts", "payments"),
    "embed":      ("embed",),
    "payments":   ("payments", "tools"),
    "reindex":    ("tools",),
    "adoption":   (),
    "light":      ("counts", "composition", "series", "history", "ard_publishers",
                   "manifests", "publishers_top"),
    "heavy":      ("tools", "embed", "payments"),
}


def _stat_groups() -> dict:
    from . import directory, embed      # both import store; resolved at call time
    return {
        "counts":         compute_counts,
        "tools":          compute_tool_counts,
        "payments":       compute_payment_counts,
        "history":        compute_history_counts,
        "ard_publishers": compute_ard_publisher_counts,
        "embed":          embed.compute_status,
        "series":         lambda c: compute_daily_series(c, SERIES_DAYS),
        "composition":    directory.compute_composition,
        "manifests":      compute_manifest_adoption,
        "publishers_top": lambda c: compute_top_publishers(c, 50),
    }


def refresh_stats(conn: sqlite3.Connection, groups=None) -> dict:
    """Recompute the named groups (all when None) and store them. Returns ms per group.

    Each computation reads in its own statements under WAL, so it never blocks a
    writer and needs no index lock; the only write is one small row per group.
    """
    fns = _stat_groups()
    names = list(fns) if groups is None else [g for g in groups if g in fns]
    took = {}
    for g in names:
        t0 = time.time()
        data = fns[g](conn)
        ms = int((time.time() - t0) * 1000)
        conn.execute("INSERT INTO index_stats(grp, computed_at, took_ms, data) VALUES(?,?,?,?) "
                     "ON CONFLICT(grp) DO UPDATE SET computed_at=excluded.computed_at, "
                     "took_ms=excluded.took_ms, data=excluded.data",
                     (g, int(time.time()), ms, json.dumps(data)))
        conn.commit()
        took[g] = ms
    return took


def stat(conn: sqlite3.Connection, group: str) -> dict:
    """The stored snapshot of one group. O(1).

    A group never computed (a fresh database, a test fixture) is computed once
    here and stored. On the production index that happens exactly once, at the
    first refresh, never in front of a visitor afterwards.
    """
    try:
        row = conn.execute("SELECT data FROM index_stats WHERE grp=?", (group,)).fetchone()
    except sqlite3.OperationalError:
        row = None
    if row is not None:
        return json.loads(row[0])
    data = _stat_groups()[group](conn)
    try:
        conn.execute("INSERT OR REPLACE INTO index_stats(grp, computed_at, took_ms, data) "
                     "VALUES(?,?,?,?)", (group, int(time.time()), 0, json.dumps(data)))
        conn.commit()
    except sqlite3.OperationalError:
        pass                    # a read-only connection still gets the numbers
    return data


def stats_as_of(conn: sqlite3.Connection, group: str = "counts") -> int | None:
    """When a group was last computed, unix seconds."""
    try:
        row = conn.execute("SELECT computed_at FROM index_stats WHERE grp=?", (group,)).fetchone()
        return int(row[0]) if row else None
    except sqlite3.OperationalError:
        return None


def counts(conn: sqlite3.Connection) -> dict:
    return stat(conn, "counts")


def tool_counts(conn: sqlite3.Connection) -> dict:
    return stat(conn, "tools")


def payment_counts(conn: sqlite3.Connection) -> dict:
    return stat(conn, "payments")


def history_counts(conn: sqlite3.Connection) -> dict:
    return stat(conn, "history")


def ard_publisher_counts(conn: sqlite3.Connection) -> dict:
    return stat(conn, "ard_publishers")


def manifest_adoption(conn) -> dict:
    return stat(conn, "manifests")


def top_publishers(conn: sqlite3.Connection, limit: int = 12) -> list[dict]:
    return stat(conn, "publishers_top")[:max(0, int(limit))]


def daily_series(conn: sqlite3.Connection, days: int = 30) -> dict:
    """A slice of the stored 90-day series. The buckets are calendar days, so the
    last `days + 1` of the wide window are exactly the narrow window's buckets."""
    full = stat(conn, "series")
    days = max(1, min(int(days), SERIES_DAYS))
    out = {"days": days}
    for k, v in full.items():
        if isinstance(v, list):
            out[k] = v[-(days + 1):]
    return out


# ---------------------------------------------------------------------------
# Pipeline record

def pipeline_start(conn: sqlite3.Connection, stage: str) -> int:
    cur = _bookkeep(conn, "INSERT INTO pipeline_runs(stage, started) VALUES(?,?)",
                    (stage, int(time.time())))
    return int(cur.lastrowid)


def _bookkeep(conn: sqlite3.Connection, sql: str, args: tuple, tries: int = 20,
              wait_s: float = 15.0) -> sqlite3.Cursor:
    """One pipeline bookkeeping write, retried while another writer holds the DB.

    The busy timeout covers a short wait; a stage that worked for hours must not be
    reported as failed because its one-row record met a writer for longer than that.
    Rolls back between tries so a failed attempt never leaves a transaction open on
    this long-lived connection.
    """
    for i in range(tries):
        try:
            cur = conn.execute(sql, args)
            conn.commit()
            return cur
        except sqlite3.OperationalError as e:
            try:
                conn.rollback()
            except sqlite3.Error:
                pass
            msg = str(e)
            if ("locked" not in msg and "busy" not in msg) or i == tries - 1:
                raise
            time.sleep(wait_s)
    raise RuntimeError("unreachable")


def pipeline_end(conn: sqlite3.Connection, run_id: int, outcome: str,
                 cause: str | None = None, detail: str | None = None) -> None:
    _bookkeep(conn, "UPDATE pipeline_runs SET ended=?, outcome=?, cause=?, detail=? WHERE id=?",
              (int(time.time()), outcome, cause, (detail or "")[:2000], run_id))


def last_good(conn: sqlite3.Connection, stage: str) -> int | None:
    """When `stage` last ended ok, unix seconds."""
    try:
        row = conn.execute("SELECT MAX(ended) FROM pipeline_runs WHERE stage=? AND outcome='ok'",
                           (stage,)).fetchone()
        return int(row[0]) if row and row[0] else None
    except sqlite3.OperationalError:
        return None
