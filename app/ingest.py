"""Fill the index.

Three sources, in descending order of what they are worth:

  1. The official MCP Registry. 8,000+ servers, the largest catalogue of
     callable resources in existence, and none of the four ARD registries
     ingests it. This alone puts our index an order of magnitude ahead.
  2. The four upstream ARD registries, harvested by probing them across a broad
     query battery. Mirroring them means our fast path (`federation: none`)
     already contains what a live fan-out would find.
  3. Direct crawl of the four discovery paths on seed domains, which is the only
     way a small publisher who is in nobody's index gets found.
"""
from __future__ import annotations

import asyncio
import re
import sqlite3
import json
import time
import urllib.parse
from html import unescape

import httpx

from . import config, store

HEADERS = {"user-agent": config.USER_AGENT}

# A broad battery, used to harvest upstream indexes. Registries return only a
# page at a time, so coverage comes from asking many different things.
PROBE_QUERIES = [
    "web search", "scrape a website", "browser automation", "send an email",
    "query a database", "postgres", "sql", "vector database", "image generation",
    "video", "audio transcription", "text to speech", "pdf", "documents",
    "spreadsheet", "calendar", "crm", "sales", "marketing", "analytics",
    "payments", "invoicing", "accounting", "crypto", "blockchain", "wallet",
    "github", "git", "code review", "testing", "deployment", "kubernetes",
    "docker", "aws", "cloud", "monitoring", "logging", "security", "scanning",
    "authentication", "identity", "slack", "discord", "telegram", "social media",
    "linkedin", "twitter", "youtube", "maps", "geocoding", "weather", "travel",
    "flights", "hotels", "ecommerce", "shopping", "inventory", "shipping",
    "legal", "contracts", "compliance", "healthcare", "medical", "science",
    "research", "papers", "translation", "language", "summarisation",
    "knowledge base", "memory", "rag", "embeddings", "agents", "workflow",
    "automation", "scheduling", "notifications", "sms", "voice", "telephony",
    "hr", "recruiting", "education", "finance", "stocks", "news", "sports",
    "real estate", "food", "music", "gaming", "3d", "design", "figma", "storage",
]


async def from_mcp_registry(conn, max_pages: int = 1000) -> dict:
    """Ingest the official MCP Registry: the latest version of every server.

    Each server becomes an ARD entry typed with the conformant MCP media type.
    We synthesise representativeQueries from the description when the registry
    has none, because an entry without them is one no semantic index can rank.

    It used to read 120 pages of every version of every server, sorted by name.
    The last runs before 2026-09-10 logged exactly 12,000 rows: the same first
    names on every run, while servers later in the alphabet, which is most of
    what was published each week, never arrived. `version=latest` returns one
    row per server, so the whole registry fits in a few hundred pages, and the
    result says whether the walk reached the end.
    """
    n = pages = deprecated = 0
    cursor = None
    async with httpx.AsyncClient(headers=HEADERS, timeout=25) as client:
        for _ in range(max_pages):
            url = "https://registry.modelcontextprotocol.io/v0/servers?limit=100&version=latest"
            if cursor:
                url += f"&cursor={cursor}"
            try:
                r = await client.get(url)
                if r.status_code != 200:
                    break
                d = r.json()
            except Exception:
                break
            servers = d.get("servers") or []
            if not servers:
                break
            pages += 1
            for s in servers:
                sv = s.get("server") or s
                name = sv.get("name") or ""
                if not name:
                    continue
                official = ((s.get("_meta") or {})
                            .get("io.modelcontextprotocol.registry/official") or {})
                status = official.get("status")
                if status == "deleted":
                    continue
                remotes = sv.get("remotes") or []
                url_ = (remotes[0].get("url") if remotes else None) or \
                       f"https://registry.modelcontextprotocol.io/v0/servers?search={name}"
                desc = sv.get("description") or ""
                # MCP names are reverse-DNS with a slash: "io.alterlab/mcp-server".
                # The left half is the real publisher; attributing every server to
                # the registry that lists it would collapse thousands of distinct
                # publishers into one and make publisher facets useless.
                ns, _, leaf = name.partition("/")
                pub = ns if "." in ns else "registry.modelcontextprotocol.io"
                leaf = (leaf or ns).replace("/", ".")
                entry = {
                    "identifier": f"urn:air:{pub}:mcp:{leaf}",
                    "displayName": sv.get("title") or name,
                    "type": "application/mcp-server-card+json",
                    "url": url_,
                    "description": desc,
                    "version": sv.get("version"),
                    # Deprecated servers stay findable, labelled, because a caller
                    # may still depend on one; the registry is the one who says so.
                    "tags": ["mcp", "mcp-registry"] + (["deprecated"] if status == "deprecated" else []),
                    "_inferredQueries": _queries_from(desc, sv.get("title") or name),
                }
                if store.upsert_entry(conn, entry, "mcp-registry"):
                    n += 1
                    deprecated += status == "deprecated"
            conn.commit()
            cursor = (d.get("metadata") or {}).get("nextCursor")
            if not cursor:
                break
    return {"source": "mcp-registry", "entries": n, "pages": pages,
            "deprecated": deprecated, "complete": not cursor}


def _queries_from(desc: str, name: str) -> list[str]:
    """A usable stand-in when a publisher gave no representative queries.

    Not invention: it restates the publisher's own description as the kind of
    request it answers, so the semantic index has something true to match on.
    """
    d = (desc or "").strip().rstrip(".")
    if not d:
        return [f"use {name}"]
    first = d.split(".")[0].strip()
    out = [first.lower()] if len(first) > 12 else []
    out.append(f"{name} for this task".lower())
    return out[:3]


# Consecutive failed queries after which an upstream is left for the rest of a run.
HARVEST_GIVE_UP_AFTER = 5


async def from_upstreams(conn, queries: list[str] | None = None) -> list[dict]:
    """Harvest the upstream registries across the probe battery.

    An upstream that stops answering is left for the rest of the run after
    HARVEST_GIVE_UP_AFTER consecutive failures. Before 2026-11-04 one that timed out
    on every query cost 96 x 20 s, about 45 minutes, inside the ingest, under the index
    lock, for zero entries; the read-only jobs queued behind it. Live federation has
    had a circuit breaker for that since September; the harvest had none.
    """
    qs = queries or PROBE_QUERIES
    stats = []
    async with httpx.AsyncClient(headers={**HEADERS, "content-type": "application/json"},
                                 timeout=20) as client:
        for uid, name, url, source in config.UPSTREAMS:
            n = 0
            failed_in_a_row = 0
            abandoned = None
            for q in qs:
                if failed_in_a_row >= HARVEST_GIVE_UP_AFTER:
                    abandoned = f"{failed_in_a_row} queries in a row failed"
                    break
                try:
                    r = await client.post(url, json={"query": {"text": q}, "pageSize": 100})
                    if r.status_code != 200:
                        failed_in_a_row += 1
                        continue
                    failed_in_a_row = 0
                    for e in (r.json().get("results") or []):
                        if isinstance(e, dict) and store.upsert_entry(conn, e, uid):
                            n += 1
                    # Commit per query, not per upstream. SQLite takes one
                    # writer, and an open transaction here spanned every
                    # remaining POST in the battery: the lock was held for the
                    # eight minutes this stage runs, and a publisher submitting
                    # in that window was refused with "index is mid-maintenance"
                    # after waiting out the busy timeout. Happened to a real
                    # publisher on 2026-09-01, three times in five minutes.
                    conn.commit()
                except Exception:
                    failed_in_a_row += 1
                    continue
                await asyncio.sleep(0.05)
            conn.commit()
            if abandoned:
                # Not ok: the last time it answered stays the last time it answered.
                stats.append({"source": uid, "entries": n, "abandoned": abandoned})
                continue
            conn.execute("""INSERT INTO registries(id,name,search_url,source,entries_seen,last_ok)
                            VALUES(?,?,?,?,?,?)
                            ON CONFLICT(id) DO UPDATE SET entries_seen=excluded.entries_seen,
                                                          last_ok=excluded.last_ok""",
                         (uid, name, url, source, n, int(time.time())))
            conn.commit()
            stats.append({"source": uid, "entries": n})
    return stats


PATHS = ["/.well-known/ard.json", "/.well-known/ai-catalog.json"]



def _flush(conn, pending: list[tuple], tries: int = 6) -> bool:
    """Write the crawl_seen batch, waiting out a busy writer.

    An unhandled `database is locked` here used to end the whole crawl. With a
    supervised service that means a restart loop that never advances, because
    the next run hits the same contended moment. Retry with backoff, and on
    persistent failure keep the batch rather than dropping the record of work
    already done.
    """
    if not pending:
        return True
    delay = 0.5
    for _ in range(tries):
        try:
            conn.executemany("""INSERT INTO crawl_seen(domain,last_crawl,status,entries,manifest_path)
                VALUES(?,?,?,?,?) ON CONFLICT(domain) DO UPDATE SET
                last_crawl=excluded.last_crawl, status=excluded.status,
                entries=excluded.entries,
                -- Never overwrite an observed path with NULL: a later crawl
                -- that times out must not erase what an earlier one saw.
                manifest_path=COALESCE(excluded.manifest_path, crawl_seen.manifest_path)""",
                pending)
            conn.commit()
            pending.clear()
            return True
        except sqlite3.OperationalError as e:
            if "locked" not in str(e).lower():
                raise
            time.sleep(delay)
            delay = min(delay * 2, 20)
    print("    warning: could not commit crawl batch, will retry next flush", flush=True)
    return False


MAX_DOC_BYTES = 5_000_000      # one entry document
MAX_HEAD_BYTES = 262_144       # how much of a homepage is read for <link>
MAX_NEST_DEPTH = 4             # ARD 1.0, section 5.2: the recommended depth
MAX_NESTED_DOCS = 25           # documents followed per publisher, all levels
MAX_NESTED_ENTRIES = 5_000
CATALOG_TYPE = "application/ai-catalog+json"

_LINK_TAG = re.compile(r"<link\b[^>]*>", re.I)
_ATTR = re.compile(r"""([a-zA-Z-]+)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))""")
_RELS = {"ai-catalog", "ard"}


def rel_targets(link_headers: list[str], html: str, base: str) -> list[str]:
    """Where a response says its entries are: the `Link` header first, then
    `<link>` elements, both relation names alike (ARD 1.0, section 5.1)."""
    out: list[str] = []
    for h in link_headers:
        for m in re.finditer(r"<([^>]*)>([^<]*)", h or ""):
            rel = re.search(r"""\brel\s*=\s*(?:"([^"]*)"|([^\s;,"]+))""", m.group(2), re.I)
            if rel and _RELS & set((rel.group(1) or rel.group(2) or "").lower().split()):
                out.append(urllib.parse.urljoin(base, m.group(1).strip()))
    for tag in _LINK_TAG.findall(html or ""):
        at = {k.lower(): (x or y or z) for k, x, y, z in _ATTR.findall(tag)}
        if at.get("href") and _RELS & set(at.get("rel", "").lower().split()):
            out.append(urllib.parse.urljoin(base, unescape(at["href"]).strip()))
    return [u for u in dict.fromkeys(out) if u.startswith(("https://", "http://"))]


def _entry_document(raw: bytes) -> dict | None:
    """A JSON object carrying `entries`, whatever media type it came with: 1.0
    forbids refusing a document on that ground."""
    try:
        d = json.loads(raw)
    except Exception:
        return None
    return d if isinstance(d, dict) and isinstance(d.get("entries"), list) else None


async def _get_followed(client: httpx.AsyncClient, url: str) -> dict | None:
    """Fetch a document whose address a publisher chose, not us. Every hop is
    checked against the private-address guard, because a link or a nested entry
    could otherwise point this fetcher at our own network."""
    from . import resolve
    for _ in range(4):
        host = urllib.parse.urlsplit(url).hostname
        if not host or not await asyncio.to_thread(resolve.is_safe_target, host):
            return None
        async with client.stream("GET", url, follow_redirects=False) as r:
            if r.is_redirect:
                url = urllib.parse.urljoin(url, r.headers.get("location", ""))
                if not url.startswith(("https://", "http://")):
                    return None
                continue
            if r.status_code != 200:
                return None
            buf = b""
            async for part in r.aiter_bytes():
                buf += part
                if len(buf) > MAX_DOC_BYTES:
                    return None
            return _entry_document(buf)
    return None


async def _homepage_document(client: httpx.AsyncClient, base: str) -> dict | None:
    async with client.stream("GET", base + "/") as r:
        links, final = r.headers.get_list("link"), str(r.url)
        html = b""
        if "html" in r.headers.get("content-type", ""):
            async for part in r.aiter_bytes():
                html += part
                if len(html) > MAX_HEAD_BYTES or b"</head>" in html:
                    break
    merged: list[dict] = []
    for u in rel_targets(links, html.decode("utf-8", "replace"), final)[:4]:
        try:
            d = await _get_followed(client, u)
        except Exception:
            continue
        if d:
            merged.append(d)
    return _merge_documents(merged)


def _merge_documents(docs: list[dict]) -> dict | None:
    """One document out of several. The same identifier at two names is one
    artifact, and the first copy wins."""
    if not docs:
        return None
    seen: set = set()
    entries = []
    for d in docs:
        here = set()
        for e in d["entries"]:
            # (identifier, version) names one entry; two versions are two entries.
            k = ((str(e.get("identifier") or e.get("url") or ""), str(e.get("version") or ""))
                 if isinstance(e, dict) else ("", ""))
            if k[0] and k in seen:
                continue
            here.add(k)
            entries.append(e)
        seen |= here
    return {**docs[0], "entries": entries}


async def _with_nested(client: httpx.AsyncClient, doc: dict) -> dict:
    """Read the catalogues an entry of type `application/ai-catalog+json`
    refers to, by `url` or inline in `data`, to the recommended depth and never
    the same address twice."""
    visited: set = set()
    docs, level = [doc], [doc]
    total = len(doc["entries"])
    for _ in range(MAX_NEST_DEPTH):
        nxt = []
        for d in level:
            for e in d["entries"]:
                if not isinstance(e, dict) or str(e.get("type") or "").split(";")[0].strip().lower() != CATALOG_TYPE:
                    continue
                if len(docs) + len(nxt) > MAX_NESTED_DOCS or total >= MAX_NESTED_ENTRIES:
                    break
                inner, u = e.get("data"), e.get("url")
                if isinstance(inner, dict):
                    child = inner if isinstance(inner.get("entries"), list) else None
                elif isinstance(u, str) and u.startswith(("https://", "http://")) and u not in visited:
                    visited.add(u)
                    try:
                        child = await _get_followed(client, u)
                    except Exception:
                        child = None
                else:
                    child = None
                if child:
                    child = {**child, "entries": child["entries"][:MAX_NESTED_ENTRIES - total]}
                    total += len(child["entries"])
                    nxt.append(child)
        if not nxt:
            break
        docs += nxt
        level = nxt
    return doc if len(docs) == 1 else _merge_documents(docs)


async def fetch_manifest(dom: str, client: httpx.AsyncClient | None = None
                         ) -> tuple[dict | None, str | None]:
    """The network half of a crawl. No database, so it can run on the event
    loop with nothing held.

    Resolves a domain the way ARD 1.0 requires (section 5.1): both well-known
    names are read and their entries merged, a document is never refused over
    its media type, and where neither path answers the homepage's `Link` header
    and `<link>` elements are honoured under both relation names. The second
    value is the first well-known path that answered, or None when the entries
    were found through a relation."""
    base = dom if dom.startswith("http") else f"https://{dom}"
    own = client is None
    if own:
        client = httpx.AsyncClient(headers=HEADERS, timeout=config.CRAWL_TIMEOUT_S,
                                   follow_redirects=True)

    async def well_known(path: str) -> dict | None:
        try:
            r = await client.get(base + path)
            if r.status_code == 200 and len(r.content) <= MAX_DOC_BYTES:
                return _entry_document(r.content)
        except Exception:
            pass
        return None

    try:
        got = await asyncio.gather(*(well_known(p) for p in PATHS))
        hit = next((p for p, d in zip(PATHS, got) if d), None)
        doc = _merge_documents([d for d in got if d])
        if doc is None:
            try:
                doc = await _homepage_document(client, base)
            except Exception:
                doc = None
        if doc is None:
            return None, None
        return await _with_nested(client, doc), hit
    finally:
        if own:
            await client.aclose()


def _without_placeholder_queries(e: dict) -> dict:
    """Drop representative queries that carry no signal.

    Generated manifests fill the field with the resource's own name ("Use X"),
    one line per tag ("agent for crypto"), or the description repeated word for
    word: in one 172-entry catalogue, 682 of 853 queries were like that. The
    field is the strongest ranking signal we have, so filler there outranks a
    publisher who wrote real queries. Everything else is kept as published.
    """
    rq = e.get("representativeQueries")
    if not isinstance(rq, list) or not rq:
        return e
    name = str(e.get("displayName") or "").strip().lower()
    desc = str(e.get("description") or "").strip().lower().rstrip(".")
    keep = []
    for q in rq:
        s = str(q).strip()
        low = s.lower().rstrip(".")
        if not s or (desc and low == desc):
            continue
        if name and low in (name, f"use {name}", f"try {name}", f"call {name}"):
            continue
        if re.fullmatch(r"agent for \S+", low):
            continue
        keep.append(s)
    return e if len(keep) == len(rq) else {**e, "representativeQueries": keep}


_SEMVER = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)"
                     r"(?:-((?:0|[1-9]\d*|\d*[A-Za-z-][0-9A-Za-z-]*)(?:\.(?:0|[1-9]\d*|\d*[A-Za-z-][0-9A-Za-z-]*))*))?"
                     r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?$", re.A)


def _precedence(v: str) -> tuple | None:
    """Semantic Versioning precedence as a sortable key; None when not SemVer."""
    m = _SEMVER.match(v or "")
    if not m:
        return None
    pre = tuple((0, int(x), "") if x.isdigit() else (1, 0, x) for x in m.group(4).split(".")) if m.group(4) else ()
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)), 0 if pre else 1, pre)


def latest_versions(entries: list) -> list:
    """One entry per identifier, the latest: SemVer precedence when every version
    is SemVer, else `updatedAt` when every entry has one, else the first listed
    (ARD 1.0, 4.6). The index holds one row per identifier, so without this the
    last version in document order won."""
    from datetime import datetime
    groups: dict[str, list] = {}
    for e in entries:
        if isinstance(e, dict) and e.get("identifier"):
            groups.setdefault(str(e["identifier"]), []).append(e)
    drop: set[int] = set()
    for g in groups.values():
        if len(g) < 2:
            continue
        keys = [_precedence(str(e.get("version") or "")) for e in g]
        if any(k is None for k in keys):
            when = [store.rfc3339(e.get("updatedAt")) for e in g]
            try:
                keys = [datetime.fromisoformat(w.upper().replace("Z", "+00:00")) for w in when] if all(when) else [0] * len(g)
            except ValueError:
                keys = [0] * len(g)
        best = keys.index(max(keys))
        drop |= {id(e) for i, e in enumerate(g) if i != best}
    return [e for e in entries if id(e) not in drop]


def index_manifest(conn, dom: str, data: dict, hit_path: str | None,
                   strict: bool = True, source: str = "crawl") -> int:
    """The write half: upsert every entry of a fetched manifest in one
    transaction and record the crawl. Pure SQLite, so a request can run it in
    a thread on its own connection (`main._index_write`) and never on the loop.

    `source` is who caused this, not who wrote it. It defaults to `crawl` because
    the bulk crawler is the usual caller, and the submit doors pass `submitted`
    so a deliberate submission is not filed as something we happened to find.
    Getting this wrong is invisible until someone counts submissions from the
    entries table and publishes the answer.

    `strict` is for the submit path: a locked index must surface as the
    exception so the caller can answer `busy` and queue the submission. The
    bulk crawler passes False and rides through contention entry by entry, as
    it always did, because one dropped entry there is cheaper than one dropped
    domain."""
    got = 0
    for e in latest_versions(data.get("entries") or []):
        if not isinstance(e, dict):
            continue
        e = _without_placeholder_queries(e)
        try:
            if store.upsert_entry(conn, e, source):
                got += 1
        except sqlite3.OperationalError:
            if strict:
                raise
            # Contended writer: give it a moment rather than dropping
            # the publisher we just successfully fetched.
            time.sleep(1.0)
            try:
                if store.upsert_entry(conn, e, source):
                    got += 1
            except Exception:
                continue
        except Exception:
            # A malformed entry from a third party is expected, not
            # exceptional. Skip it and keep crawling.
            continue
    if strict:
        conn.execute("""INSERT INTO crawl_seen(domain,last_crawl,status,entries,manifest_path)
            VALUES(?,?,?,?,?) ON CONFLICT(domain) DO UPDATE SET
            last_crawl=excluded.last_crawl, status=excluded.status,
            entries=excluded.entries,
            manifest_path=COALESCE(excluded.manifest_path, crawl_seen.manifest_path)""",
            (dom, int(time.time()), "found" if got else "none", got, hit_path))
        conn.commit()
    else:
        # Bound the transaction to one domain. These writes run inside a
        # gather of up to 2000 coroutines, so without this the lock is held
        # for the whole chunk while every one of them is still fetching.
        # A failed commit leaves the transaction open and its write lock held on this
        # long-lived connection, across every fetch that follows, until some later
        # commit succeeds (the page cache did exactly this on 2026-12-11). Retry briefly,
        # then roll back: the domain is crawled again on the next run.
        for _ in range(3):
            try:
                conn.commit()
                break
            except sqlite3.OperationalError:
                time.sleep(1.0)
        else:
            try:
                conn.rollback()
            except sqlite3.Error:
                pass
            got = 0
    return got


async def _live_proxies(proxies: list[str]) -> list[str]:
    """The proxies that can fetch a known page right now."""
    async def ok(p: str) -> bool:
        try:
            async with httpx.AsyncClient(proxy=p, timeout=15, headers=HEADERS) as c:
                r = await c.get("https://example.com/")
            return r.status_code < 500
        except Exception:
            return False
    alive = await asyncio.gather(*(ok(p) for p in proxies))
    return [p for p, a in zip(proxies, alive) if a]


async def crawl_domains(conn, domains: list[str], concurrency: int | None = None,
                        skip_seen_hours: int = 168, max_seconds: float | None = None) -> dict:
    """Fetch the well-known paths across a domain list.

    This is where an index is actually won. The only other general crawler in
    the ecosystem covers the Tranco top 100K, so every publisher below that rank
    is invisible everywhere, and those are precisely the ones who need finding.

    Resumable by design: a run over hundreds of thousands of domains will be
    interrupted, and re-fetching what we checked yesterday wastes the budget that
    should go on domains we have never seen.

    `max_seconds` stops it between chunks. A crawl holds the index lock for as
    long as it runs, and one that ran six hours made the six-hourly ingest give
    up waiting twice in one day, so the index went unrefreshed. Stopping early
    loses nothing: the next run skips what this one recorded.
    """
    import itertools, random

    conc = concurrency or config.CRAWL_CONCURRENCY
    cutoff = int(time.time()) - skip_seen_hours * 3600
    already = {r[0] for r in conn.execute(
        "SELECT domain FROM crawl_seen WHERE last_crawl > ?", (cutoff,))}
    todo = [d for d in (x.strip().lower() for x in domains) if d and d not in already]

    proxies = config.CRAWL_PROXIES or [None]
    if config.CRAWL_PROXIES:
        # A dead proxy makes every fetch fail, and a failed fetch is recorded as
        # "none" (no manifest), so the crawl would mark every domain it touches as
        # empty. From late November to early December that happened 375,997 times
        # through rotated-out proxies. Test each one first; with none alive, crawl
        # nothing and record nothing.
        proxies = await _live_proxies(config.CRAWL_PROXIES)
        if not proxies:
            print("    no crawl proxy answered; nothing crawled, nothing recorded", flush=True)
            return {"considered": len(domains), "crawled": 0, "skipped_recent": 0,
                    "publishers_found": 0, "entries": 0, "stopped_early": True,
                    "error": "no_live_proxy"}
    pool = itertools.cycle(proxies)
    sem = asyncio.Semaphore(conc)
    found = entries = checked = 0
    pending: list[tuple] = []
    net_dead = False

    async def guarded_flush():
        # 2026-12-09: the box lost its network mid-run, after the proxy check at
        # the start had passed, and 807 domains were recorded as "none". A block
        # of results with nothing found is normal at our hit rate only rarely, so
        # before writing one, ask the proxies again; if none answers, drop the
        # block and stop: an outage is not a finding.
        nonlocal net_dead
        if net_dead:
            pending.clear()
            return
        if not pending:
            return
        block = list(pending)
        pending.clear()
        if not any(p[2] == "found" for p in block) and not await _live_proxies(proxies):
            net_dead = True
            print(f"    network check failed; {len(block)} results discarded, crawl stopped", flush=True)
            return
        if not _flush(conn, block):
            pending.extend(block)  # _flush keeps a batch it could not write; so do we

    clients = [httpx.AsyncClient(headers=HEADERS, timeout=config.CRAWL_TIMEOUT_S,
                                 follow_redirects=True, proxy=p,
                                 limits=httpx.Limits(max_connections=conc))
               for p in proxies]

    async def one(dom: str, client: httpx.AsyncClient):
        nonlocal found, entries, checked
        async with sem:
            data, hit_path = await fetch_manifest(dom, client)
        checked += 1
        got = 0
        if data:
            got = index_manifest(conn, dom, data, hit_path, strict=False)
            if got:
                found += 1; entries += got
        # Record WHICH path answered. This used to be dropped here, so every
        # publisher the crawler found had a manifest and no record of where,
        # and `verified_manifests` (which counts a non-null path) undercounted
        # by every domain crawled since the column was added. The value was
        # known three lines up the whole time.
        pending.append((dom, int(time.time()), "found" if got else "none", got, hit_path))
        if len(pending) >= 400:
            await guarded_flush()

    stopped = False
    t_end = time.monotonic() + max_seconds if max_seconds else None
    try:
        # Chunked so a very large seed list does not build hundreds of thousands
        # of coroutine objects before a single request goes out.
        CH = 2000
        for i in range(0, len(todo), CH):
            if t_end is not None and time.monotonic() >= t_end:
                stopped = True
                print(f"    time box reached at {i}/{len(todo)}; the next run resumes from here",
                      flush=True)
                break
            batch = todo[i:i + CH]
            await asyncio.gather(*(one(d, clients[j % len(clients)])
                                   for j, d in enumerate(batch)))
            await guarded_flush()
            if net_dead:
                stopped = True
                break
            print(f"    crawled {min(i+CH, len(todo))}/{len(todo)}  publishers={found}  entries={entries}",
                  flush=True)
    finally:
        for c_ in clients:
            await c_.aclose()
    return {"considered": len(domains), "crawled": checked,
            "skipped_recent": len(domains) - len(todo),
            "publishers_found": found, "entries": entries, "stopped_early": stopped,
            **({"error": "network_lost"} if net_dead else {})}
