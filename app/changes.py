"""What changed in a tool, and when we saw it.

An agent, or the person who approved one, decides to use a tool by reading its name, its
description and its input schema. All three belong to somebody else and can change the day
after. This module keeps a dated record: each reading of a server's `tools/list` is compared
with the previous reading, and every difference is one row.

**What a row claims.** That two readings differ, the date of each, and how. A change happened
at some moment between `seen_before` and `seen_after`; we never say when exactly, and we never
say why. A change is not a fault and "no change" is not safety, so nothing here is a score.

**What counts as breaking.** Only what can make a call that used to be valid fail: the tool is
gone, an input became required, an input is gone, or an input changed type.

**What we refuse to infer.** A server that did not answer, or that answered with an empty
list, tells us nothing about its tools: the last reading stays and no row is written. A schema
too large to have been stored whole is not compared.

It has its own database file. The record is append-only history, the index is current state,
and a job that writes one must never hold a lock on the other.

    python -m app.changes delta <delta.db>          after an index refresh
    python -m app.changes skills <skills.jsonl>     after the skill files were read
    python -m app.changes snapshot <tools.jsonl[.gz]> [unix time]
"""
from __future__ import annotations

import gzip
import json
import os
import re
import sqlite3
import sys
import time
import zlib
from collections import Counter
from itertools import groupby
from pathlib import Path
from typing import Iterable, Iterator

from . import config

DB = Path(os.getenv("NEURONTO_CHANGES_DB", str(config.DATA_DIR / "changes.db")))

BREAKING = {"tool_removed", "input_required", "input_removed", "input_type_changed"}
KINDS = {
    "tool_added": "a new tool appeared",
    "tool_removed": "a tool is gone",
    "input_required": "an input is now required",
    "input_optional": "an input is no longer required",
    "input_added": "a new optional input appeared",
    "input_removed": "an input is gone",
    "input_type_changed": "an input changed type",
    "description_changed": "the description was rewritten",
    "skill_changed": "the skill file changed",
}
MAX_TEXT = 2000

_SCHEMA = """
CREATE TABLE IF NOT EXISTS servers(
  id INTEGER PRIMARY KEY, url TEXT UNIQUE NOT NULL, key TEXT, name TEXT, host TEXT NOT NULL,
  kind TEXT NOT NULL DEFAULT 'mcp-server', first_read INTEGER, last_read INTEGER, reads INTEGER DEFAULT 0,
  tools INTEGER DEFAULT 0, changes INTEGER DEFAULT 0, breaking INTEGER DEFAULT 0, last_change INTEGER);
CREATE INDEX IF NOT EXISTS ix_servers_host ON servers(host);
CREATE INDEX IF NOT EXISTS ix_servers_key ON servers(key);
CREATE TABLE IF NOT EXISTS tools_now(
  server_id INTEGER NOT NULL, tool TEXT NOT NULL, description BLOB, contract BLOB, first_seen INTEGER,
  PRIMARY KEY(server_id, tool)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS changes(
  id INTEGER PRIMARY KEY, server_id INTEGER NOT NULL, tool TEXT NOT NULL, kind TEXT NOT NULL,
  breaking INTEGER NOT NULL, input TEXT, before TEXT, after TEXT, seen_before INTEGER, seen_after INTEGER);
CREATE INDEX IF NOT EXISTS ix_changes_server ON changes(server_id, id);
CREATE INDEX IF NOT EXISTS ix_changes_when ON changes(seen_after, id);
CREATE TABLE IF NOT EXISTS runs(
  id INTEGER PRIMARY KEY, started INTEGER, ended INTEGER, source TEXT, read INTEGER, compared INTEGER,
  changed INTEGER, rows INTEGER, breaking_servers INTEGER, detail TEXT);
"""

_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_PHONE = re.compile(r"(?<![\w/.-])\+\d[\d\s().-]{7,16}\d(?!\w)")
_WS = re.compile(r"\s+")


def scrub(text) -> str:
    """One line, with addresses and phone numbers removed. Published text is somebody's words,
    and a contact detail inside a tool description is not ours to republish."""
    s = _WS.sub(" ", str(text or "")).strip()
    s = re.sub(r"\[(?:redacted )?(email|phone|secret)(?: redacted)?\]", r"[\1]", s, flags=re.I)
    return _PHONE.sub("[phone]", _EMAIL.sub("[email]", s))


_MASK = re.compile(r"\[(?:email|phone|secret)\]")


def same_text(a: str, b: str) -> bool:
    """Equal, or equal apart from a contact detail that was removed from only one of the two."""
    if a == b:
        return True
    for x, y in ((a, b), (b, a)):
        if _MASK.search(x):
            parts = [re.escape(p) for p in _MASK.split(x)]
            if len(parts) < 12 and re.fullmatch(".{0,80}?".join(parts), y):
                return True
    return False


def connect(readonly: bool = False) -> sqlite3.Connection:
    if readonly:
        c = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=10, check_same_thread=False)
    else:
        DB.parent.mkdir(parents=True, exist_ok=True)
        c = sqlite3.connect(str(DB), timeout=60)
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA synchronous=NORMAL")
        c.executescript(_SCHEMA)
    c.row_factory = sqlite3.Row
    return c


def norm_url(u: str) -> str:
    return (u or "").strip().rstrip("/")


def host_of(u: str) -> str:
    return u.split("/")[2].lower() if "//" in u else ""


# ------------------------------------------------------------------ the contract of a tool

def _type(spec, depth: int = 0) -> str:
    """The type of one input as a caller must satisfy it, spelled one way."""
    if not isinstance(spec, dict) or depth > 3:
        return "any"
    if isinstance(spec.get("enum"), list):
        return "enum"
    t = spec.get("type")
    if isinstance(t, list):
        return "|".join(sorted(str(x) for x in t if x != "null")) or "any"
    if t == "array":
        return f"array<{_type(spec.get('items'), depth + 1)}>"
    if isinstance(t, str):
        return t
    for k in ("anyOf", "oneOf"):
        if isinstance(spec.get(k), list):
            got = {_type(x, depth + 1) for x in spec[k] if not (isinstance(x, dict) and x.get("type") == "null")}
            return "|".join(sorted(got)) or "any"
    return "any"


def contract(schema) -> dict | None:
    """Input names, their types and which are required. None when the schema cannot be read whole."""
    if schema in (None, ""):
        return {"p": {}, "r": []}
    if isinstance(schema, str):
        try:
            schema = json.loads(schema)
        except ValueError:
            return None
    if not isinstance(schema, dict):
        return None
    props = schema.get("properties")
    props = props if isinstance(props, dict) else {}
    req = schema.get("required")
    req = sorted({x for x in req if isinstance(x, str)}) if isinstance(req, list) else []
    return {"p": {str(k): _type(v) for k, v in props.items()}, "r": req}


def _compatible(a: str, b: str) -> bool:
    """A type that only became wider, or was not stated before or after, breaks no caller."""
    if a == b or b == "any" or a == "any":
        return True
    if a == "integer" and "number" in b.split("|"):
        return True
    return set(a.split("|")) <= set(b.split("|"))


def diff(old: dict, new: dict) -> list[tuple]:
    """(kind, tool, input, before, after) for two {tool: (description, contract)} readings."""
    out = []
    for t in sorted(set(old) - set(new)):
        out.append(("tool_removed", t, None, old[t][0][:MAX_TEXT], None))
    for t in sorted(set(new) - set(old)):
        out.append(("tool_added", t, None, None, new[t][0][:MAX_TEXT]))
    for t in sorted(set(old) & set(new)):
        (d0, c0), (d1, c1) = old[t], new[t]
        if not same_text(d0, d1):
            out.append(("description_changed", t, None, d0[:MAX_TEXT], d1[:MAX_TEXT]))
        if c0 is None or c1 is None:
            continue
        p0, p1, r0, r1 = c0["p"], c1["p"], set(c0["r"]), set(c1["r"])
        for k in sorted(set(p0) | set(p1) | r0 | r1):
            had, has = k in p0 or k in r0, k in p1 or k in r1
            if k in r1 and k not in r0:
                out.append(("input_required", t, k, "optional" if had else "absent", "required"))
            elif had and not has:
                out.append(("input_removed", t, k, p0.get(k), None))
                continue
            elif has and not had:
                out.append(("input_added", t, k, None, p1.get(k)))
                continue
            elif k in r0 and k not in r1:
                out.append(("input_optional", t, k, "required", "optional"))
            if k in p0 and k in p1 and not _compatible(p0[k], p1[k]):
                out.append(("input_type_changed", t, k, p0[k], p1[k]))
    return out


# ------------------------------------------------------------------ writing the record

_z = lambda s: zlib.compress(s.encode("utf-8"), 6)
_uz = lambda b: zlib.decompress(b).decode("utf-8") if b else ""


def record(c: sqlite3.Connection, url: str, tools: dict | None, ts: int, key: str = "", name: str = "",
           kind: str = "mcp-server") -> list[tuple]:
    """One reading of one server. `tools` maps name -> (description, contract), or None when the
    reading found the same list as before. Returns the differences written."""
    url = norm_url(url)
    s = c.execute("SELECT * FROM servers WHERE url=?", (url,)).fetchone()
    if s and (s["last_read"] or 0) >= ts:
        return []                                            # an older reading adds nothing
    if tools is None:
        if s:
            c.execute("UPDATE servers SET last_read=?, reads=reads+1 WHERE id=?", (ts, s["id"]))
        return []
    if not tools:
        return []                                            # an empty answer is not evidence of removal
    if s is None:
        sid = c.execute("INSERT INTO servers(url,key,name,host,kind,first_read,last_read,reads,tools) "
                        "VALUES(?,?,?,?,?,?,?,1,?)", (url, key, scrub(name)[:200], host_of(url), kind, ts, ts, len(tools))).lastrowid
        c.executemany("INSERT INTO tools_now VALUES(?,?,?,?,?)",
                      [(sid, t, _z(d), _z(json.dumps(k, sort_keys=True)), ts) for t, (d, k) in tools.items()])
        return []
    sid = s["id"]
    old, raw = {}, {}
    for r in c.execute("SELECT tool, description, contract FROM tools_now WHERE server_id=?", (sid,)):
        old[r["tool"]] = (_uz(r["description"]), json.loads(_uz(r["contract"]) or "null"))
    rows = diff(old, tools)
    if rows:
        c.executemany("INSERT INTO changes(server_id,kind,tool,input,before,after,breaking,seen_before,seen_after) "
                      "VALUES(?,?,?,?,?,?,?,?,?)",
                      [(sid, *r, int(r[0] in BREAKING), s["last_read"], ts) for r in rows])
    gone = set(old) - set(tools)
    c.executemany("DELETE FROM tools_now WHERE server_id=? AND tool=?", [(sid, t) for t in gone])
    for t, v in tools.items():
        if t not in old:
            c.execute("INSERT INTO tools_now VALUES(?,?,?,?,?)", (sid, t, _z(v[0]), _z(json.dumps(v[1], sort_keys=True)), ts))
        elif old[t] != v:
            c.execute("UPDATE tools_now SET description=?, contract=? WHERE server_id=? AND tool=?",
                      (_z(v[0]), _z(json.dumps(v[1], sort_keys=True)), sid, t))
    b = sum(1 for r in rows if r[0] in BREAKING)
    c.execute("UPDATE servers SET last_read=?, reads=reads+1, tools=?, changes=changes+?, breaking=breaking+?, "
              "last_change=CASE WHEN ? THEN ? ELSE last_change END, key=COALESCE(NULLIF(?,''),key), "
              "name=COALESCE(NULLIF(?,''),name) WHERE id=?",
              (ts, len(tools), len(rows), b, len(rows), ts, key, scrub(name)[:200], sid))
    return rows


SAME_READING = 12 * 3600
_HOST = re.compile(r"https?://([A-Za-z0-9][A-Za-z0-9.-]{2,120})")


def record_skill(c: sqlite3.Connection, url: str, key: str, name: str, sha: str, text: str | None, ts: int) -> bool:
    """One reading of one skill file. The row says how much changed and which web addresses are
    new in it, because a skill is instructions: a new address in it is the part worth looking at."""
    url = norm_url(url)
    now = {"sha": sha, "lines": len(text.splitlines()) if text else None,
           "hosts": sorted({h.lower().rstrip(".") for h in _HOST.findall(text or "")})[:200]}
    s = c.execute("SELECT id, last_read FROM servers WHERE url=?", (url,)).fetchone()
    body = zlib.compress((text or "")[:200000].encode("utf-8"), 6)
    if s is None:
        sid = c.execute("INSERT INTO servers(url,key,name,host,kind,first_read,last_read,reads,tools) VALUES(?,?,?,?,'skill',?,?,1,0)",
                        (url, key, scrub(name)[:200], host_of(url), ts, ts)).lastrowid
        c.execute("INSERT INTO tools_now VALUES(?,?,?,?,?)", (sid, "SKILL.md", body, _z(json.dumps(now)), ts))
        return False
    if ts - s["last_read"] < SAME_READING:      # listed twice in one pass: one reading, not two
        return False
    old = c.execute("SELECT description, contract FROM tools_now WHERE server_id=?", (s["id"],)).fetchone()
    was = json.loads(_uz(old["contract"])) if old else {}
    changed = was.get("sha") not in (None, sha)
    if changed:
        if text and old["description"]:
            a, b = Counter(_uz(old["description"]).splitlines()), Counter((text or "")[:200000].splitlines())
            before, after = f"{was.get('lines')} lines", f"{now['lines']} lines: {sum((b - a).values())} added, {sum((a - b).values())} removed"
        else:
            before, after = "file", "different file"
        new_hosts = [h for h in now["hosts"] if h not in set(was.get("hosts") or [])]
        if new_hosts:
            after += "; new web addresses: " + ", ".join(new_hosts[:8])
        c.execute("INSERT INTO changes(server_id,kind,tool,input,before,after,breaking,seen_before,seen_after) VALUES(?,?,?,?,?,?,0,?,?)",
                  (s["id"], "skill_changed", "SKILL.md", None, before, after, s["last_read"], ts))
        c.execute("UPDATE tools_now SET description=?, contract=? WHERE server_id=?", (body, _z(json.dumps(now)), s["id"]))
    c.execute("UPDATE servers SET last_read=?, reads=reads+1, changes=changes+?, last_change=CASE WHEN ? THEN ? ELSE last_change END WHERE id=?",
              (ts, int(changed), int(changed), ts, s["id"]))
    return changed


def ingest_skills(path: str) -> dict:
    c, st, t0 = connect(), {"read": 0, "changed": 0}, int(time.time())
    with open(path, encoding="utf-8") as f:
        for i, line in enumerate(f, 1):
            r = json.loads(line)
            st["read"] += 1
            st["changed"] += record_skill(c, r["url"], r["key"], r.get("name") or "", r["sha"], r.get("text"), r["ts"])
            if i % 300 == 0:
                c.commit()
    c.execute("INSERT INTO runs(started,ended,source,read,changed) VALUES(?,?,'skills',?,?)", (t0, int(time.time()), st["read"], st["changed"]))
    c.commit()
    c.close()
    return st


def ingest(readings: Iterable[tuple], source: str, commit_every: int = 200) -> dict:
    """readings: (url, key, name, ts, tools or None)."""
    c = connect()
    t0 = int(time.time())
    known = {r[0] for r in c.execute("SELECT url FROM servers")}
    st = {"read": 0, "compared": 0, "changed": 0, "rows": 0, "breaking_servers": 0}
    for i, (url, key, name, ts, tools) in enumerate(readings, 1):
        rows = record(c, url, tools, ts, key, name)
        st["read"] += 1
        st["compared"] += norm_url(url) in known
        st["changed"] += bool(rows)
        st["rows"] += len(rows)
        st["breaking_servers"] += any(r[0] in BREAKING for r in rows)
        if i % commit_every == 0:
            c.commit()
    c.execute("INSERT INTO runs(started,ended,source,read,compared,changed,rows,breaking_servers) VALUES(?,?,?,?,?,?,?,?)",
              (t0, int(time.time()), source, st["read"], st["compared"], st["changed"], st["rows"], st["breaking_servers"]))
    c.commit()
    c.close()
    return st


def from_snapshot(path: str, ts: int | None = None) -> Iterator[tuple]:
    """A published tools snapshot, one JSON object per tool, rows of one server together."""
    op = gzip.open if path.endswith(".gz") else open

    def rows():
        with op(path, "rt", encoding="utf-8") as f:
            for line in f:
                r = json.loads(line)
                if r.get("introspection_status", "ok") == "ok" and r.get("endpoint"):
                    yield r
    done = set()
    for url, grp in groupby(rows(), key=lambda r: norm_url(r["endpoint"])):
        if url in done:                                      # the same endpoint listed twice
            continue
        done.add(url)
        tools, first = {}, None
        for r in grp:
            first = first or r
            n = r.get("tool") or r.get("tool_name")
            if n:
                tools[n] = (scrub(r.get("description", r.get("tool_description"))), contract(r.get("input_schema")))
        yield (url, first.get("server") or first.get("server_identifier") or "", first.get("server_name") or "",
               int(first.get("verified_at") or ts or time.time()), tools)


def from_delta(path: str) -> Iterator[tuple]:
    """The delta an index refresh produced: full tool lists for servers whose list changed,
    and only the date for the ones read and found the same."""
    d = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    d.row_factory = sqlite3.Row
    seen = set()
    for r in d.execute("SELECT key, url, display_name, mcp_checked, mcp_status, _tools FROM entries "
                       "WHERE type_family='mcp-server' AND mcp_status='ok' AND mcp_checked IS NOT NULL"):
        u = norm_url(r["url"])
        if u in seen:
            continue
        seen.add(u)
        tools = None
        if r["_tools"]:
            tools = {t["name"]: (scrub(t["description"]), contract(t["input_schema"])) for t in d.execute(
                "SELECT name, description, input_schema FROM tools WHERE entry_key=?", (r["key"],)) if t["name"]}
        yield u, r["key"], r["display_name"] or "", int(r["mcp_checked"]), tools


# ------------------------------------------------------------------ reading the record

def day(ts) -> str | None:
    return time.strftime("%Y-%m-%d", time.gmtime(ts)) if ts else None


def _row(r, text: bool = False) -> dict:
    out = {"server": r["url"], "serverName": r["name"] or None, "tool": r["tool"], "change": r["kind"],
           "meaning": KINDS.get(r["kind"], r["kind"]), "breaking": bool(r["breaking"]),
           "between": [day(r["seen_before"]), day(r["seen_after"])]}
    if r["input"]:
        out["input"] = r["input"]
        out["before"], out["after"] = r["before"], r["after"]
    elif text:
        out["before"], out["after"] = r["before"], r["after"]
    return out


def available() -> bool:
    return DB.exists()


def summary(c: sqlite3.Connection, url: str) -> dict | None:
    s = c.execute("SELECT * FROM servers WHERE url=?", (norm_url(url),)).fetchone()
    if not s:
        return None
    return {"readings": s["reads"], "firstReading": day(s["first_read"]), "lastReading": day(s["last_read"]),
            "tools": s["tools"], "changes": s["changes"], "breakingChanges": s["breaking"],
            "lastChangeSeen": day(s["last_change"])}


def history(c: sqlite3.Connection, url: str, limit: int = 200) -> list[dict]:
    return [_row(r, text=True) for r in c.execute(
        "SELECT c.*, s.url, s.name FROM changes c JOIN servers s ON s.id=c.server_id WHERE s.url=? "
        "ORDER BY c.seen_after DESC, c.breaking DESC, c.id LIMIT ?", (norm_url(url), limit))]


def servers_of(c: sqlite3.Connection, host: str, limit: int = 50) -> list[dict]:
    return [{"server": r["url"], "name": r["name"] or None, **(summary(c, r["url"]) or {})} for r in c.execute(
        "SELECT url, name FROM servers WHERE host=? ORDER BY breaking DESC, changes DESC LIMIT ?", (host.lower(), limit))]


def recent(c: sqlite3.Connection, breaking: bool = False, kind: str = "", limit: int = 100, after: int = 0, per_host: int = 5) -> list[dict]:
    """The newest changes, one row each, at most `per_host` for each host so one operator cannot fill the page."""
    q = ("SELECT * FROM (SELECT c.*, s.url, s.name, ROW_NUMBER() OVER (PARTITION BY s.host ORDER BY c.breaking DESC, c.id) rn "
         "FROM changes c JOIN servers s ON s.id=c.server_id WHERE c.seen_after > ?")
    a: list = [after or (c.execute("SELECT COALESCE(MAX(seen_after),0) FROM changes").fetchone()[0] - 8 * 86400)]
    if breaking:
        q += " AND c.breaking=1"
    if kind in KINDS:
        q += " AND c.kind=?"
        a.append(kind)
    q += f") WHERE rn<={int(per_host)} ORDER BY seen_after DESC, breaking DESC, id LIMIT ?"
    return [_row(r) for r in c.execute(q, (*a, limit))]


def corpus(c: sqlite3.Connection) -> dict:
    """How often tools change, over every server read at least twice."""
    one = lambda q, *a: c.execute(q, a).fetchone()[0] or 0
    n2 = one("SELECT COUNT(*) FROM servers WHERE reads>1 AND kind='mcp-server'")
    # A host can run thousands of near-identical servers, so every share is also given per host.
    h2 = one("SELECT COUNT(DISTINCT host) FROM servers WHERE reads>1 AND kind='mcp-server'")
    share = lambda cond: {"servers": one(f"SELECT COUNT(*) FROM servers WHERE reads>1 AND kind='mcp-server' AND {cond}"),
                          "hosts": one(f"SELECT COUNT(DISTINCT host) FROM servers WHERE reads>1 AND kind='mcp-server' AND {cond}")}
    only = lambda k: f"EXISTS (SELECT 1 FROM changes x WHERE x.server_id=servers.id AND x.kind='{k}')"
    return {
        "generated": int(time.time()),
        "from": day(one("SELECT MIN(first_read) FROM servers")), "to": day(one("SELECT MAX(last_read) FROM servers")),
        "serversOnRecord": one("SELECT COUNT(*) FROM servers WHERE kind='mcp-server'"),
        "toolsOnRecord": one("SELECT SUM(tools) FROM servers WHERE kind='mcp-server'"),
        "readAtLeastTwice": {"servers": n2, "hosts": h2},
        "changed": share("changes>0"), "breaking": share("breaking>0"),
        "removedATool": share(only("tool_removed")), "addedRequiredInput": share(only("input_required")),
        "onlyDescriptions": share("changes>0 AND NOT EXISTS (SELECT 1 FROM changes x WHERE x.server_id=servers.id "
                                  "AND x.kind<>'description_changed')"),
        "skills": {"onRecord": one("SELECT COUNT(*) FROM servers WHERE kind='skill'"), "readAtLeastTwice": one("SELECT COUNT(*) FROM servers WHERE kind='skill' AND reads>1"),
                   "changed": one("SELECT COUNT(*) FROM servers WHERE kind='skill' AND reads>1 AND changes>0")},
        "byKind": {r[0]: r[1] for r in c.execute("SELECT kind, COUNT(*) FROM changes GROUP BY 1 ORDER BY 2 DESC")},
        "meaning": KINDS, "breakingMeans": sorted(BREAKING),
        "method": ("Each reading is the server's own answer to tools/list. Two readings are compared tool by tool: the "
                   "description, and the names, types and required flags of the top-level inputs. A change happened "
                   "between the two dates given, not on either of them. A server that did not answer, or answered with an "
                   "empty list, produces no row."),
        "limitations": [
            "Servers behind a sign-in cannot be read, so they are not here.",
            "Two changes between readings that cancel out are not seen.",
            "Email addresses and phone numbers inside descriptions are removed before comparing.",
            "A change is a fact about a text, not a verdict on the server. No change is not a safety statement.",
        ]}


def main(argv: list[str]) -> int:
    if len(argv) < 3 or argv[1] not in ("delta", "snapshot", "skills"):
        print(__doc__)
        return 2
    if argv[1] == "delta":
        st = ingest(from_delta(argv[2]), "refresh")
    elif argv[1] == "skills":
        st = ingest_skills(argv[2])
    else:
        st = ingest(from_snapshot(argv[2], int(argv[3]) if len(argv) > 3 else None), "snapshot:" + Path(argv[2]).name)
    print(json.dumps(st))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
