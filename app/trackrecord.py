"""The track record of a resource: what we observed, over how long, in plain facts.

Before an agent hands work to somebody else's server it has one question no listing answers:
does this thing keep working, and does it stay the way it was. We have watched long enough to
say what we saw: how many of our checks it answered, since when, and how often its tools
changed under the people using them.

It is deliberately not a reputation score. A score invites somebody to buy, farm or fake it,
and hides what it is made of. Every figure here is a count with its denominator and its dates,
from our own observations only. Nothing an operator writes, claims or pays can change it.
"""
from __future__ import annotations

import sqlite3
import time

from . import changes, reliability

NOTE = ("Observed from outside by one party, on a timer. Not an SLA, not a trust, safety or quality rating, and never for sale. "
        "A short record means we have watched for a short time, nothing else.")
_COLS = "key, identifier, display_name, url, publisher, type_family, first_seen, live, live_checked, probe_n, probe_ok, probe_first, probe_ms_sum, mcp_status, mcp_tools, mcp_checked"


def _day(ts) -> str | None:
    return time.strftime("%Y-%m-%d", time.gmtime(ts)) if ts else None


def _facts(r, ch: sqlite3.Connection | None, detail: bool) -> dict:
    rel = reliability.summarise(r)
    out = {"name": r["display_name"] or r["identifier"], "identifier": r["identifier"], "endpoint": r["url"], "kind": r["type_family"],
           "publisher": r["publisher"], "firstSeen": _day(r["first_seen"]),
           "answering": {"checks": rel["probes"], "answered": rel["answered"], "since": _day(rel["first_probe"]),
                         "lastCheck": _day(rel["last_probe"]), "answeredLastCheck": rel["currently_answering"]}}
    if rel["observed_uptime_pct"] is not None:
        out["answering"] |= {"sharePct": rel["observed_uptime_pct"], "atLeastPct": rel["lower_bound_pct"]}
    else:
        out["answering"]["shareWithheld"] = f"fewer than {reliability.MIN_PROBES} checks"
    if rel.get("mean_response_ms"):
        out["answering"]["meanResponseMs"] = rel["mean_response_ms"]
    if r["type_family"] == "mcp-server":
        s = changes.summary(ch, r["url"]) if ch is not None and r["url"] else None
        if s:
            out["tools"] = {"readings": s["readings"], "since": s["firstReading"], "lastReading": s["lastReading"], "tools": s["tools"],
                            "changes": s["changes"], "breakingChanges": s["breakingChanges"], "lastChangeSeen": s["lastChangeSeen"]}
            if s["readings"] < 2:
                out["tools"]["comparedYet"] = False
            if detail and s["changes"]:
                out["recentChanges"] = changes.history(ch, r["url"], 25)
        elif r["mcp_status"] == "auth":
            out["tools"] = {"readable": False, "why": "the server asks for a sign-in before listing its tools"}
    return out


def sentence(f: dict) -> str:
    """The record in one line a person or a model can quote."""
    a, bits = f["answering"], []
    if a["checks"]:
        bits.append(f"answered {a['answered']:,} of {a['checks']:,} checks since {a['since']}")
    else:
        bits.append("not checked yet")
    t = f.get("tools") or {}
    if t.get("readings", 0) > 1:
        n, b = t["changes"], t["breakingChanges"]
        bits.append(f"no change in {t['tools']} tools between {t['since']} and {t['lastReading']}" if not n else
                    f"{n:,} change{'s' * (n != 1)} to its tools seen since {t['since']}, {b:,} of them breaking")
    elif t.get("readable") is False:
        bits.append("its tools are behind a sign-in")
    return "; ".join(bits) + "."


def lookup(conn: sqlite3.Connection, what: str, limit: int = 25) -> dict | None:
    """`what` is an identifier from a search result, an endpoint URL, or a domain."""
    q = (what or "").strip()
    if not q:
        return None
    try:
        ch = changes.connect(readonly=True) if changes.available() else None
    except sqlite3.Error:
        ch = None
    try:
        rows = conn.execute(f"SELECT {_COLS} FROM entries WHERE key=? LIMIT 1", (q,)).fetchall()
        if not rows and "://" in q:
            u = q.rstrip("/")
            rows = conn.execute(f"SELECT {_COLS} FROM entries WHERE url IN (?,?) ORDER BY probe_n DESC LIMIT 1", (u, u + "/")).fetchall()
        if rows:
            f = _facts(rows[0], ch, True)
            return {"subject": q, "scope": "resource", "summary": sentence(f), **f, "note": NOTE}
        host = q.split("://")[-1].split("/")[0].lower()
        if "." not in host:
            return None
        rows = conn.execute(f"SELECT {_COLS} FROM entries WHERE url >= ? AND url < ? LIMIT 2000",
                            (f"https://{host}/", f"https://{host}0")).fetchall()
        if not rows:
            return None
        n, ok = sum(r["probe_n"] or 0 for r in rows), sum(r["probe_ok"] or 0 for r in rows)
        first = min((r["probe_first"] for r in rows if r["probe_first"]), default=None)
        cs = ch.execute("SELECT COUNT(*) n, SUM(reads>1) twice, SUM(changes>0) changed, SUM(breaking>0) broke, SUM(changes) c, SUM(breaking) b "
                        "FROM servers WHERE host=?", (host,)).fetchone() if ch is not None else None
        out = {"subject": host, "scope": "host", "resources": len(rows),
               "answering": {"checks": n, "answered": ok, "since": _day(first)}}
        if cs and cs["twice"]:
            out["tools"] = {"serversReadTwice": cs["twice"], "serversChanged": cs["changed"] or 0, "serversWithBreakingChanges": cs["broke"] or 0,
                            "changes": cs["c"] or 0, "breakingChanges": cs["b"] or 0}
        out["summary"] = (f"{len(rows):,} resource{'s' * (len(rows) != 1)} on this host" + (f", which answered {ok:,} of {n:,} checks since {_day(first)}" if n else ", not checked yet")
                          + (f"; {out['tools']['serversChanged']} of {cs['twice']} tool servers changed their tools" if "tools" in out else "") + ".")
        rows = sorted(rows, key=lambda r: -(r["probe_n"] or 0))[:limit]
        out["items"] = [_facts(r, ch, False) for r in rows]
        return out | {"note": NOTE}
    finally:
        if ch is not None:
            ch.close()


def compact(conn: sqlite3.Connection, keys: list[str]) -> dict[str, dict]:
    """The one-line record for a page of search results, by entry key."""
    if not keys:
        return {}
    marks = ",".join("?" * len(keys))
    out = {}
    try:
        ch = changes.connect(readonly=True) if changes.available() else None
    except sqlite3.Error:
        ch = None
    try:
        for r in conn.execute(f"SELECT {_COLS} FROM entries WHERE key IN ({marks})", keys):
            f = _facts(r, ch, False)
            a, t = f["answering"], f.get("tools") or {}
            if not a["checks"]:
                continue
            out[r["key"]] = {"checks": a["checks"], "answered": a["answered"], "since": a["since"],
                             **({"toolChanges": t["changes"], "breakingToolChanges": t["breakingChanges"]} if t.get("readings", 0) > 1 else {})}
    except sqlite3.Error:
        return {}
    finally:
        if ch is not None:
            ch.close()
    return out
