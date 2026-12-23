"""ARD 1.0 consumer resolution (spec 5.1 and 5.2), against a fake web."""
import asyncio, json, pathlib, sys
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import httpx
from app import ingest, resolve

resolve.is_safe_target = lambda h: h != "private.test"
E = lambda n, **k: {"identifier": f"urn:air:a.test:{n}", "displayName": n,
                    "type": "application/mcp-server-card+json", "url": f"https://a.test/{n}", **k}
CAT = "application/ai-catalog+json"
hits = []

def web(pages):
    def h(req):
        u = str(req.url); hits.append(u)
        if u not in pages:
            return httpx.Response(404)
        v = pages[u]
        if isinstance(v, httpx.Response):
            return v
        return httpx.Response(200, content=json.dumps(v), headers={"content-type": "text/plain"})
    return httpx.AsyncClient(transport=httpx.MockTransport(h), follow_redirects=True)

async def run(pages):
    hits.clear()
    async with web(pages) as c:
        d, p = await ingest.fetch_manifest("a.test", c)
    return ([e.get("displayName") for e in d["entries"]] if d else None), p

W = "https://a.test/.well-known/"
async def main():
    # both names are read, merged, and text/plain is not a reason to refuse
    assert await run({W+"ard.json": {"entries": [E("x"), E("y")]}, W+"ai-catalog.json": {"entries": [E("y"), E("z")]}}) == (["x", "y", "z"], "/.well-known/ard.json")
    assert await run({W+"ai-catalog.json": {"entries": [E("z")]}}) == (["z"], "/.well-known/ai-catalog.json")
    # relations, both names, header and element
    for rel in ("ard", "ai-catalog"):
        home = httpx.Response(200, content="<html></html>", headers={"content-type": "text/html", "link": f'</e.json>; rel="{rel}"'})
        assert await run({"https://a.test/": home, "https://a.test/e.json": {"entries": [E("h")]}}) == (["h"], None), rel
        home = httpx.Response(200, content=f"<head><link href='/e.json' rel='{rel}'></head>", headers={"content-type": "text/html"})
        assert await run({"https://a.test/": home, "https://a.test/e.json": {"entries": [E("h")]}}) == (["h"], None), rel
    assert ingest.rel_targets(['<a>; rel=next, <b>; rel=ard'], "", "https://a.test/") == ["https://a.test/b"]
    # nested by url and inline, a cycle ends, a private address is never fetched
    n = lambda name, u: E(name, type=CAT, url=u)
    names, _ = await run({W+"ard.json": {"entries": [n("n1", "https://b.test/1"), n("bad", "https://private.test/x"),
                                                     {"identifier": "urn:air:a.test:in", "displayName": "in", "type": CAT, "data": {"entries": [E("inline")]}}]},
                          "https://b.test/1": {"entries": [E("deep"), n("n2", "https://b.test/2")]},
                          "https://b.test/2": {"entries": [n("n3", "https://b.test/1"), E("deeper")]}})
    assert {"deep", "deeper", "inline"} <= set(names), names
    assert hits.count("https://b.test/1") == 1 and not any("private.test" in u for u in hits)
    # a redirect into a private address is refused
    names, _ = await run({W+"ard.json": {"entries": [n("r", "https://b.test/r")]}, "https://b.test/r": httpx.Response(302, headers={"location": "https://private.test/x"})})
    assert names == ["r"] and not any("private.test" in u for u in hits)
    # depth stops at four
    pages = {W+"ard.json": {"entries": [n("d0", "https://b.test/d1")]}}
    for i in range(1, 8):
        pages[f"https://b.test/d{i}"] = {"entries": [n(f"d{i}", f"https://b.test/d{i+1}")]}
    names, _ = await run(pages)
    assert names == ["d0", "d1", "d2", "d3", "d4"], names
    assert await run({}) == (None, None)
    # versions: SemVer precedence, then updatedAt, then the first listed
    v = lambda *vs: [{"identifier": "urn:air:a.test:v", "version": x, **({"updatedAt": u} if u else {})} for x, u in vs]
    pick = lambda es: [e["version"] for e in ingest.latest_versions(es)]
    assert pick(v(("1.9.0", None), ("2.0.0-rc.1", None), ("2.0.0", None), ("1.10.0", None))) == ["2.0.0"]
    assert pick(v(("2.0.0-rc.2", None), ("2.0.0-rc.10", None))) == ["2.0.0-rc.10"]
    assert pick(v(("a", "2026-01-01T00:00:00Z"), ("b", "2026-01-01T00:30:00+01:00"))) == ["a"]
    assert pick(v(("a", None), ("b", "2026-01-01T00:00:00Z"))) == ["a"]
    print("ARD 1.0 resolution: ok")
asyncio.run(main())
