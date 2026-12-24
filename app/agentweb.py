"""Three read-only answers for agents that go beyond "which tool": which company, what changed, and
what happened so far. JSON here; a deployment that has pages puts them on top.

  POST /companies/search        {"task": "...", "country": "DE", "can": ["api"], "limit": 10}
  GET  /companies/search?task=
  GET  /companies/{domain}.json one company, as its own file describes it
  GET  /companies.json          what the index holds, in counts
  GET  /changes.json            how often tools change; ?server= for one server's history
  GET  /track-record?resource=  the observed record of a resource, an endpoint or a whole host
"""
from __future__ import annotations

import sqlite3

from fastapi import FastAPI, Query, Request
from fastapi.responses import JSONResponse

from . import changes, companies, config, pagecache, trackrecord

CACHE = {"Cache-Control": "public, max-age=900"}


def _bad(detail: str, status: int = 400) -> JSONResponse:
    return JSONResponse(status_code=status, content={"error": "not_found" if status == 404 else "invalid_request", "detail": detail})


def find_company(args: dict) -> tuple[dict | None, str | None]:
    """The one implementation behind REST, MCP and A2A: (answer, None) or (None, what is wrong)."""
    task = args.get("task") if args.get("task") is not None else args.get("query")
    if not isinstance(task, str) or not task.strip():
        return None, "`task` is required: what the person wants done, in plain words, e.g. \"buy running shoes in Germany\""
    country = args.get("country") or ""
    if not isinstance(country, str):
        return None, "`country` must be a string: a country name or two-letter code"
    if country and not companies.country_code(country):
        return None, f"`country` {country[:40]!r} was not recognised. Use a two-letter code such as DE, or leave it out"
    can = args.get("can") or []
    can = [x.strip() for x in can.split(",") if x.strip()] if isinstance(can, str) else can
    if not isinstance(can, list) or any(x not in companies.CAN for x in can):
        return None, "`can` takes any of: " + ", ".join(companies.CAN)
    category = args.get("category") or ""
    if category and category not in companies.CATEGORIES:
        return None, "`category` must be one of: " + ", ".join(companies.CATEGORIES)
    try:
        limit = max(1, min(int(args.get("limit") or 10), 50))
    except (TypeError, ValueError):
        return None, "`limit` must be a whole number from 1 to 50"
    got = companies.search(task.strip()[:400], country, can, category, limit)
    return got | {"note": got.get("note") or companies.NOTE, "indexed": (companies.stats() or {}).get("listed", 0)}, None


def register(app: FastAPI, db) -> None:
    @app.post("/companies/search", tags=["companies"])
    def companies_search(body: dict) -> JSONResponse:
        """Find a company for a task, among those that publish a Personal Agent Protocol file."""
        got, bad = find_company(body)
        return _bad(bad) if bad else JSONResponse(got)

    @app.get("/companies/search", tags=["companies"])
    def companies_search_get(task: str = Query("", max_length=400), country: str = Query("", max_length=60), can: str = Query("", max_length=80),
                             category: str = Query("", max_length=20), limit: int = Query(10, ge=1, le=50)) -> JSONResponse:
        got, bad = find_company({"task": task, "country": country, "can": can, "category": category, "limit": limit})
        return _bad(bad) if bad else JSONResponse(got, headers=CACHE)

    @app.get("/companies.json", tags=["companies"])
    def companies_stats() -> JSONResponse:
        """What the company index holds. Counts only."""
        s = companies.stats()
        if not s:
            return _bad("the company index is not built yet", 404)
        return JSONResponse({**s, "page": config.PUBLIC_BASE + "/companies", "license": "CC BY 4.0"}, headers=CACHE)

    @app.get("/companies/{domain}.json", tags=["companies"])
    def company_json(domain: str) -> JSONResponse:
        """One company as its own file describes it, with what in the file does not work."""
        got = companies.get(domain[:253])
        if not got:
            return _bad("no company file on record for that domain. A company is listed when it serves "
                        "/.well-known/poppy.json on its own domain and our sweep has read it", 404)
        return JSONResponse(got, headers=CACHE)

    @app.get("/changes.json", tags=["changes"])
    def changes_json(server: str = Query("", max_length=500), breaking: int = Query(0, ge=0, le=1), kind: str = Query("", max_length=30),
                     limit: int = Query(100, ge=1, le=500)) -> JSONResponse:
        """How often MCP tools change after people start using them, and the newest changes."""
        if not changes.available():
            return _bad("no change record on this deployment yet", 404)
        c = changes.connect(readonly=True)
        try:
            if server:
                s = changes.summary(c, server)
                if s:
                    return JSONResponse({"server": server, **s, "history": changes.history(c, server, limit)}, headers=CACHE)
                rows = changes.servers_of(c, server.split("://")[-1].split("/")[0])
                return (JSONResponse({"host": server, "servers": rows}, headers=CACHE) if rows else
                        _bad("no readings of that server. We can only read servers that list their tools without a sign-in", 404))
            if kind and kind not in changes.KINDS:
                return _bad("`kind` must be one of: " + ", ".join(changes.KINDS))
            rep = pagecache.cached("changes-corpus", 3600, lambda: _corpus())
            return JSONResponse({**rep, "newest": changes.recent(c, bool(breaking), kind, limit), "license": "CC BY 4.0"}, headers=CACHE)
        except sqlite3.OperationalError as e:
            return JSONResponse(status_code=503, content={"error": "unavailable", "detail": str(e)[:120]}, headers={"retry-after": "30"})
        finally:
            c.close()

    @app.get("/track-record", tags=["track record"])
    def track_record(resource: str = Query("", max_length=500)) -> JSONResponse:
        """What we observed about a resource over time: checks answered, tools changed. Facts, no score."""
        if not resource.strip():
            return _bad("`resource` is required: an identifier from a search result, an endpoint URL, or a domain")
        got = trackrecord.lookup(db(), resource)
        return JSONResponse(got, headers=CACHE) if got else _bad("nothing on record for that resource", 404)


def _corpus() -> dict:
    c = changes.connect(readonly=True)
    try:
        return changes.corpus(c)
    finally:
        c.close()


# ------------------------------------------------------------------ the same answers over MCP

MCP_TOOLS = [
    {
        "name": "find_company",
        "title": "Find a company for a task",
        "description": (
            "Find a company that can do something for a person: sell a product, book a trip, answer about an order, open an "
            "account. Returns companies that publish a Personal Agent Protocol file (/.well-known/poppy.json) on their own "
            "domain, with how an agent starts: a conversation endpoint, an API or MCP server, or the website. Use this when "
            "the task needs a business; use find_tool or find_resource when it needs a tool. match is relevance only, not a "
            "trust or quality rating, and cannot be bought."),
        "annotations": {"title": "Find a company for a task", "readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
        "inputSchema": {
            "type": "object",
            "properties": {
                "task": {"type": "string", "description": "What the person wants, in plain words. For example: 'buy trail running shoes'."},
                "country": {"type": "string", "description": "Prefer companies based in this country: a name or two-letter code. A company with no stated country can still appear."},
                "can": {"type": "array", "items": {"type": "string", "enum": list(companies.CAN)},
                        "description": "Keep only companies whose file offers all of these: " + "; ".join(f"{k} = {v}" for k, v in companies.CAN.items()) + "."},
                "category": {"type": "string", "enum": list(companies.CATEGORIES), "description": "Keep only one line of business."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 10},
            },
            "required": ["task"],
        },
    },
    {
        "name": "track_record",
        "title": "What happened with a resource so far",
        "description": (
            "Before relying on an MCP server, API or agent, see what we observed about it over time: how many of our checks it "
            "answered and since when, and how often its tools changed, with the breaking changes listed. Takes an identifier "
            "from a search result, an endpoint URL, or a domain. Counts and dates only; it is not a trust or safety rating."),
        "annotations": {"title": "What happened with a resource so far", "readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
        "inputSchema": {
            "type": "object",
            "properties": {"resource": {"type": "string", "description": "An identifier, an endpoint URL such as https://example.com/mcp, or a domain."}},
            "required": ["resource"],
        },
    },
]


def mcp_call(conn, name: str, args: dict) -> tuple[dict, bool]:
    """(payload, is_error) for one of the tools above."""
    if name == "find_company":
        got, bad = find_company(args)
        return ({"error": bad}, True) if bad else (got, False)
    what = args.get("resource")
    if not isinstance(what, str) or not what.strip():
        return {"error": "`resource` is required: an identifier, an endpoint URL or a domain"}, True
    got = trackrecord.lookup(conn, what[:500])
    # An unknown resource is an answer, not a fault: an agent told "error" repeats the call.
    return (got or {"subject": what[:500], "onRecord": False, "note": "We have never observed this resource. That says nothing about it either way."}), False
