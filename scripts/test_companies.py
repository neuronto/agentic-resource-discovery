"""Company search: what a file is allowed to say, who is findable, and what a match means."""
import json, os, sys, tempfile
D = tempfile.mkdtemp(); os.environ["NEURONTO_COMPANIES_DB"] = os.path.join(D, "companies.db")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app import agentweb, companies as co

def doc(dom, **k):
    return {"protocol_version": "1.0", "organization": {"name": k.pop("name", dom), "domain": dom}, **({"web": {}} | k)}
def hit(dom, d, served=None, **home):
    return {"dom": dom, "url": f"https://{served or dom}/.well-known/poppy.json", "ts": 1798000000, "doc": d, "home": home}

f = co.read_file(doc("shop.example.org".replace("example.org", "acme.com"), apis=[{"type": "mcp", "url": "http://shop.acme.com/mcp"}]), "shop.acme.com")
assert f["issues"] == ["api_not_https"] and f["usable"] and f["can"] == [], f
assert not co.read_file(doc("acme.com"), "other.com")["usable"], "a file copied to another domain does not speak for it"
assert co.read_file(doc("ACME.com"), "acme.com")["usable"], "domains compare without case"
f = co.read_file(doc("acme.com", web={"browser_session_endpoint": "https://PLACEHOLDER.example/x"}), "acme.com")
assert "browser_placeholder" in f["issues"] and "browser" not in f["can"]
assert co.read_file({"protocol_version": "1.0", "organization": {"name": "x", "domain": "a.com"}}, "a.com")["issues"] == ["no_way_in"]
for junk in ({}, {"organization": None}, {"organization": {"domain": 5}, "apis": "x", "agent": [1], "web": 3, "extensions": []}):
    co.read_file(junk, "a.com")

rows = [
    hit("runfast.de", doc("runfast.de", name="RunFast", apis=[{"type": "mcp", "url": "https://runfast.de/mcp", "description": "orders"}]),
        description="Laufschuhe and running shoes for trail and road", links=["Trail shoes", "Socks"]),
    hit("shoes.com", doc("shoes.com", name="Shoes Inc", agent={"protocols": [{"type": "poppy", "endpoint": "https://shoes.com/a"}]}),
        description="Running shoes, boots and sandals shipped daily", country=["US"]),
    hit("bank.com", doc("bank.com", name="Bank"), description="Current accounts and loans for small companies", country=["US"]),
    hit("fake.com", doc("shoes.com", name="Fake running shoes"), description="Running shoes"),
    hit("adult.com", doc("adult.com"), description="Something running shoes"),
    hit("empty.com", doc("empty.com")),
]
open(D + "/h.jsonl", "w").write("\n".join(map(json.dumps, rows + [rows[0]])) + "\n{broken\n")
open(D + "/l.jsonl", "w").write("\n".join(json.dumps(x) for x in [
    {"domain": "bank.com", "category": "finance", "offers": ["open a business account"], "keywords": ["checking"]}, {"domain": "adult.com", "category": "other", "adult": True}]))
open(D + "/r.csv", "w").write("900,runfast.de\n50000,bank.com\n")
st = co.build(str(co.DB), [D + "/h.jsonl"], D + "/l.jsonl", D + "/r.csv")
assert (st["published"], st["domain_mismatch"], st["listed"]) == (6, 1, 3), st
assert st["by_band"] == {"top 1k": 1, "unranked": 4, "top 100k": 1}, st["by_band"]

names = lambda r: [x["domain"] for x in r["results"]]
assert set(names(co.search("running shoes"))) == {"runfast.de", "shoes.com"}
r = co.search("buy running shoes in Germany"); assert names(r)[0] == "runfast.de" and r["country"] == "DE" and r["results"][0]["inCountry"], r
assert names(co.search("running shoes", country="US"))[0] == "shoes.com"
assert names(co.search("running shoes", can=["api"])) == ["runfast.de"]
assert names(co.search("open an account for my business"))[0] == "bank.com"
r = co.search("running shoes in Japan"); assert r["results"] and "known to be in JP" in r["note"], r
assert names(co.search("book a flight to space")) == [], "no shared words, no result"
assert co.search("zzzz")["results"] == [] and co.search('" OR * ( -')["results"] == [], "query syntax is text"
assert co.place_in("shoes for us in winter")[0] == "", "'us' in a sentence is not a country"
assert co.circumstance("send flowers to my mother") == {"mother"} and co.circumstance("running shoes") == set() == co.circumstance("donate to charity")
assert co.get("www.runfast.de")["domain"] == "runfast.de" and co.get("nope.com") is None

assert co.country_said("The best pet store in India, in India since 1999") == "IN"
assert co.country_said("Handmade in Italy") == "" == co.country_said("Shops in France and in Spain") == co.country_said("Join us in winter")

ok = lambda **a: agentweb.find_company(a)
assert ok(task="running shoes", can="api")[0]["results"] and ok(task="")[1] and ok(task=5)[1] and ok(task="x", can=["fly"])[1] and ok(task="x", country="Narnia")[1] and ok(task="x", limit="ten")[1]
ino = os.stat(co.DB).st_ino; co.build(D + "/new.db", [D + "/h.jsonl"], previous=str(co.DB)); os.replace(D + "/new.db", co.DB)
assert co.get("bank.com")["category"] is None, "a swapped file is picked up without a restart"
open(D + "/g.jsonl", "w").write(json.dumps({"dom": "bank.com", "gone": 404, "ts": 1799000000}) + "\n" + json.dumps({"dom": "shoes.com", "gone": 404, "ts": 1}) + "\n")
co.build(D + "/g.db", [D + "/h.jsonl", D + "/g.jsonl"]); os.replace(D + "/g.db", co.DB)
assert co.get("bank.com") is None and co.get("shoes.com"), "the newest reading decides, whatever the file order"
print("test_companies: ok")
