"""Company search: which company can do this, and how does an agent start with it.

A company that wants to be served by personal agents publishes one file on its own domain,
`/.well-known/poppy.json` (the Personal Agent Protocol). It says how an agent may talk to the
company, which APIs it offers and how a person signs in. The protocol leaves one question
open on purpose: an agent that knows the task but not the company has to find it by search.
This is that search.

**What is in it.** Only companies whose file we fetched from their own domain. A file names the
domain it speaks for; when that is not the host that served it, the protocol tells agents not to
use it, so it is counted in the statistics and left out of the results.

**What orders the results.** How well the company's own words match the task. Popularity, traffic
rank and payment play no part, and relevance says nothing about whether a company is any good.

**What is ours and what is theirs.** Name, description, endpoints: theirs, from the file and the
homepage. `category` and `offers`: a reading of the homepage by a language model, marked as such.

The database is built offline and swapped in whole, so a search never waits for a writer.

    python -m app.companies build <out.db> --hits hits*.jsonl [--labels labels.jsonl] [--ranks ranks.csv]
"""
from __future__ import annotations

import glob
import json
import math
import os
import re
import sqlite3
import sys
import threading
import time
from pathlib import Path

from . import config

DB = Path(os.getenv("NEURONTO_COMPANIES_DB", str(config.DATA_DIR / "companies.db")))

CATEGORIES = {
    "fashion": "Fashion and accessories", "beauty": "Beauty and personal care", "health": "Health and medical",
    "food": "Food and drink", "restaurants": "Restaurants and delivery", "home": "Home and garden",
    "electronics": "Electronics and appliances", "sports": "Sports and outdoors", "kids": "Kids and baby",
    "pets": "Pets", "gifts": "Gifts, flowers and hobbies", "marketplace": "Marketplaces and general retail",
    "travel": "Travel and hotels", "transport": "Transport and delivery", "automotive": "Cars and automotive",
    "tickets": "Events, tickets and entertainment", "media": "Media and publishing", "education": "Education",
    "jobs": "Jobs and recruiting", "realestate": "Real estate", "finance": "Banking and finance",
    "insurance": "Insurance", "telecom": "Telecom and internet", "software": "Software and online services",
    "business": "Business services and supplies", "local": "Local and home services",
    "public": "Public bodies and nonprofits", "other": "Other",
}
CAN = {
    "conversation": "answers an agent in a conversation",
    "api": "offers an API or MCP server to agents",
    "browser": "lets an agent's browser join a session on its website",
    "checkout": "declares commerce through UCP",
    "tasks": "publishes the tasks it handles elsewhere",
}

_SCHEMA = """
CREATE TABLE companies(
  id INTEGER PRIMARY KEY, domain TEXT UNIQUE NOT NULL, name TEXT, description TEXT, category TEXT, offers TEXT,
  sells_to TEXT, country TEXT, country_from TEXT, city TEXT, lang TEXT, currency TEXT, platform TEXT,
  usable INTEGER NOT NULL, issues TEXT, version TEXT, ways TEXT, can TEXT, extensions TEXT, sign_in TEXT,
  logo TEXT, url TEXT, band TEXT, adult INTEGER DEFAULT 0, first_seen INTEGER, checked INTEGER, listed INTEGER NOT NULL);
CREATE INDEX ix_co_cat ON companies(listed, category);
CREATE INDEX ix_co_country ON companies(listed, country);
CREATE VIRTUAL TABLE companies_fts USING fts5(name, offers, description, headings, links, place, keywords,
  content='', tokenize="porter unicode61 remove_diacritics 2");
CREATE TABLE meta(k TEXT PRIMARY KEY, v TEXT);
"""
_WEIGHTS = "5.0, 6.0, 4.0, 2.5, 1.2, 2.0, 3.0"
_SAYS = "{name offers description keywords place}"   # what the company says it does; menus and headings also say "my account" and "power bank"
WEAK = 0.35                                          # what a word found only in a menu or a heading counts
NEAR = 0.5                                           # how much it counts that the words stand together in one offer
SIDE = 0.35                                          # what a word about the circumstances counts ("for my mother")
MIN_MATCH = 0.65                                      # under this, nothing: a wrong company is worse than none

# ISO 3166 codes with the names people write. Only used to read a location, never to guess one.
COUNTRIES = {
    "US": "united states|usa|us|america|united states of america", "GB": "united kingdom|uk|great britain|england|scotland|wales",
    "DE": "germany|deutschland", "FR": "france", "ES": "spain|españa|espana", "IT": "italy|italia", "NL": "netherlands|holland|nederland",
    "BE": "belgium|belgië|belgique", "AT": "austria|österreich", "CH": "switzerland|schweiz|suisse", "PL": "poland|polska",
    "SE": "sweden|sverige", "NO": "norway|norge", "DK": "denmark|danmark", "FI": "finland|suomi", "IE": "ireland", "PT": "portugal",
    "CZ": "czechia|czech republic|česko", "SK": "slovakia|slovensko", "HU": "hungary|magyarország", "RO": "romania|românia", "BG": "bulgaria",
    "GR": "greece", "HR": "croatia|hrvatska", "SI": "slovenia", "RS": "serbia", "LT": "lithuania", "LV": "latvia", "EE": "estonia",
    "UA": "ukraine", "TR": "turkey|türkiye|turkiye", "IL": "israel", "AE": "united arab emirates|uae|dubai", "SA": "saudi arabia", "EG": "egypt",
    "ZA": "south africa", "NG": "nigeria", "KE": "kenya", "MA": "morocco", "IN": "india", "PK": "pakistan", "BD": "bangladesh",
    "CN": "china", "HK": "hong kong", "TW": "taiwan", "JP": "japan", "KR": "south korea|korea", "SG": "singapore", "MY": "malaysia",
    "TH": "thailand", "VN": "vietnam|viet nam", "ID": "indonesia", "PH": "philippines", "AU": "australia", "NZ": "new zealand",
    "CA": "canada", "MX": "mexico|méxico", "BR": "brazil|brasil", "AR": "argentina", "CL": "chile", "CO": "colombia", "PE": "peru|perú",
    "RU": "russia", "KZ": "kazakhstan", "IS": "iceland", "LU": "luxembourg", "CY": "cyprus", "MT": "malta",
}
_NAME2CC = {n: cc for cc, names in COUNTRIES.items() for n in names.split("|")}
_TLD = {cc.lower(): cc for cc in COUNTRIES if cc not in ("CO", "IS", "GB")} | {"uk": "GB"}
_GENERIC_TLD_USE = {"co", "io", "ai", "me", "tv", "to", "in"}          # sold worldwide, says nothing about a place
_TLD = {k: v for k, v in _TLD.items() if k not in _GENERIC_TLD_USE} | {"co.in": "IN"}

STOP = set("""a an and any are as at be buy by can could do find for from get give good best cheap have help how i in into is it like
looking me my near need new of on online or order our please purchase shop show some someone somewhere store that the their them there
this to today tomorrow up us want we what where which who will with would you your company companies service services website
kaufen bestellen buchen acheter commander comprar comprare kopen günstig
der die das und ein eine für in im mit von zu el la los las un una de para con le les des du et pour""".split())
_VERB = set("hire book send rent sell find compare plan create manage track open donate translate apply sign pay ask talk".split())
_WORD = re.compile(r"[^\W_]+(?:['’][^\W_]+)?", re.U)
_EMAIL = re.compile(r"[\w.+-]{1,64}@[\w-]{1,63}(?:\.[\w-]{1,63})+")
_PLACEHOLDER = re.compile(r"placeholder|your[-_]?(?:domain|company|site)|example\.(?:com|org|net)|localhost|127\.0\.0\.1|todo", re.I)


def country_code(v) -> str:
    s = str(v or "").strip()
    if len(s) == 2 and s.upper() in COUNTRIES:
        return s.upper()
    return "GB" if s.upper() == "UK" else _NAME2CC.get(s.lower(), "")


_IN = re.compile(r"(?<!made )(?<!designed )(?<!crafted )(?<!handmade )(?<!printed )(?<!manufactured )(?<!roasted )(?<!born )"
                 r"\b(?:in|across|throughout) (?:the )?(" + "|".join(sorted((re.escape(n) for n in _NAME2CC if len(n) > 3), key=len, reverse=True)) + r")\b", re.I)


def country_said(text: str) -> str:
    """The one country a company says it works in ("the best pet store in India"). Two countries named is no answer."""
    found = {_NAME2CC[m.lower()] for m in _IN.findall(text or "")}
    return found.pop() if len(found) == 1 else ""


def _s(v, n: int = 300) -> str:
    return re.sub(r"\s+", " ", _EMAIL.sub("", v)).strip()[:n] if isinstance(v, str) else ""


def _d(v) -> dict:
    return v if isinstance(v, dict) else {}


def _l(v) -> list:
    return v if isinstance(v, list) else []


# ------------------------------------------------------------------ reading one file

def read_file(doc: dict, served_by: str) -> dict:
    """What a poppy.json says, and what in it an agent cannot use. `served_by` is the final host."""
    org, web, auth = _d(doc.get("organization")), _d(doc.get("web")), _d(doc.get("auth"))
    issues, ways, can = [], [], []
    dom = _s(org.get("domain"), 253).lower()
    host = served_by.lower()
    if not dom:
        issues.append("no_domain")
    elif dom != host:
        issues.append("domain_mismatch")

    def usable_url(u, what: str) -> bool:
        if not isinstance(u, str) or not u:
            issues.append(f"{what}_missing_url")
        elif not u.startswith("https://"):
            issues.append(f"{what}_not_https")
        elif _PLACEHOLDER.search(u):
            issues.append(f"{what}_placeholder")
        else:
            return True
        return False

    for p in _l(_d(doc.get("agent")).get("protocols"))[:10]:
        if isinstance(p, dict) and usable_url(p.get("endpoint"), "agent"):
            ways.append({"way": "conversation", "protocol": _s(p.get("type"), 40), "url": p["endpoint"][:500],
                         "about": _s(p.get("description")), **({"needsSignIn": True} if p.get("access") == "signed_in" else {})})
            can.append("conversation")
    for a in _l(doc.get("apis"))[:20]:
        if isinstance(a, dict) and usable_url(a.get("url"), "api"):
            ways.append({"way": "api", "protocol": _s(a.get("type"), 40), "url": a["url"][:500], "about": _s(a.get("description"))})
            can.append("api")
    if web.get("browser_session_endpoint"):
        if usable_url(web["browser_session_endpoint"], "browser"):
            ways.append({"way": "browser", "url": web["browser_session_endpoint"][:500], "about": "an agent's browser joins a session here"})
            can.append("browser")
    ext = _d(doc.get("extensions"))
    if "ucp" in ext or any(w.get("protocol") == "ucp" for w in ways):
        can.append("checkout")
    if usable_url(_d(doc.get("tasks")).get("endpoint"), "tasks") if doc.get("tasks") else False:
        can.append("tasks")
    if "web" in doc and not web.get("disabled") and not any(w["way"] == "browser" for w in ways):
        ways.append({"way": "website", "url": f"https://{dom or host}/", "about": "an agent browses the site as a signed-out visitor"})
    if not any(k in doc for k in ("agent", "apis", "web")):
        issues.append("no_way_in")
    if not doc.get("protocol_version"):
        issues.append("no_version")
    sign = "off" if auth.get("disabled") is True else ("offered" if auth.get("scopes") or auth.get("issuer") else "not stated")
    return {"domain": dom or host, "name": _s(org.get("name"), 160), "logo": _s(org.get("logo_uri"), 500),
            "version": _s(str(doc.get("protocol_version") or doc.get("version") or ""), 12), "ways": ways,
            "can": [k for k in CAN if k in can], "extensions": sorted(_s(k, 80) for k in ext)[:20], "sign_in": sign,
            "scopes": {_s(k, 80): _s(v, 200) for k, v in list(_d(auth.get("scopes")).items())[:20]},
            "issues": sorted(set(issues)),
            "usable": not ({"domain_mismatch", "no_domain", "no_way_in"} & set(issues)) and bool(ways)}


def band_of(rank: int | None) -> str:
    if not rank:
        return "unranked"
    for top, name in ((1000, "top 1k"), (10000, "top 10k"), (100000, "top 100k"), (1000000, "top 1M")):
        if rank <= top:
            return name
    return "unranked"


def _tld_country(host: str) -> str:
    parts = host.split(".")
    return _TLD.get(".".join(parts[-2:])) or _TLD.get(parts[-1], "")


def build(out: str, hits: list[str], labels: str = "", ranks: str = "", previous: str = "", sweep: str = "") -> dict:
    """Read the sweep's hits and write a fresh database. Returns the counts."""
    lab = {}
    if labels and os.path.exists(labels):
        for line in open(labels, encoding="utf-8"):
            r = json.loads(line)
            lab[r["domain"]] = r
    rank = {}
    if ranks and os.path.exists(ranks):
        for line in open(ranks, encoding="utf-8"):
            a, b = line.rstrip().split(",", 1)
            rank[b.lower()] = int(a)
    first = {}
    if previous and os.path.exists(previous):
        p = sqlite3.connect(f"file:{previous}?mode=ro", uri=True)
        first = dict(p.execute("SELECT domain, first_seen FROM companies"))
        p.close()
    got: dict[str, dict] = {}
    published = mismatch = 0
    seen_dom, issue_n, band_n, ver_n = set(), {}, {}, {}
    # The newest reading of each domain counts; a later "no longer there" removes it.
    latest: dict[str, tuple] = {}
    for path in hits:
        with open(path, "rb") as fh:
            at = 0
            for raw in fh:
                try:
                    h = json.loads(raw)
                    k, ts = h["dom"], int(h.get("ts") or 0)
                    if k not in latest or ts >= latest[k][2]:
                        latest[k] = (path, at, ts, "doc" not in h)
                except (ValueError, KeyError, TypeError):
                    pass
                at += len(raw)
    for path in dict.fromkeys(hits):
        with open(path, "rb") as fh:
            for at in sorted(v[1] for v in latest.values() if v[0] == path and not v[3]):
                fh.seek(at)
                h = json.loads(fh.readline())
                seen_dom.add(h["dom"])
                f = read_file(h["doc"], h["url"].split("/")[2])
                r = rank.get(h["dom"])
                published += 1
                b = band_of(r)
                band_n[b] = band_n.get(b, 0) + 1
                mismatch += "domain_mismatch" in f["issues"]
                f |= {"hit": {x: h[x] for x in ("url", "ts", "home") if x in h}, "rank": r}
                k = f["domain"]
                old = got.get(k)
                if old is None or (f["usable"], -(r or 10**9)) > (old["usable"], -(old["rank"] or 10**9)):
                    got[k] = f                                   # two listed domains can lead to one company
    if os.path.exists(out):
        os.remove(out)
    c = sqlite3.connect(out)
    c.executescript(_SCHEMA)
    n = {"listed": 0}
    for k in sorted(got):
        f = got[k]
        h, hm = f["hit"], _d(f["hit"].get("home"))
        L = lab.get(k) or {}
        desc = _s(hm.get("description"), 400)
        if len(desc) < 25:
            desc = _s(L.get("summary"), 300) or desc or _s(hm.get("title"), 200)
        cc, src = "", ""
        for v in _l(hm.get("country")):
            cc = cc or country_code(v)
        src = "address" if cc else ""
        if not cc and _tld_country(k):
            cc, src = _tld_country(k), "domain"
        if not cc and country_said(f"{_s(hm.get('title'), 200)} . {desc}"):
            cc, src = country_said(f"{_s(hm.get('title'), 200)} . {desc}"), "own words"
        offers = [_s(x, 60) for x in _l(L.get("offers")) if _s(x, 60)][:8]
        cat = L.get("category") if L.get("category") in CATEGORIES else ("other" if L else "")
        name = f["name"] or _s(hm.get("site_name"), 100) or k
        adult = int(bool(L.get("adult")))
        # A page nobody can describe helps nobody choose. It stays countable, not findable.
        parked = bool(L.get("placeholder"))
        listed = int(f["usable"] and not adult and not parked and bool(desc or offers))
        for i in f["issues"]:
            issue_n[i] = issue_n.get(i, 0) + 1
        ver_n[f["version"]] = ver_n.get(f["version"], 0) + 1
        ts = int(h.get("ts") or time.time())
        cur = c.execute(
            "INSERT INTO companies(domain,name,description,category,offers,sells_to,country,country_from,city,lang,currency,platform,"
            "usable,issues,version,ways,can,extensions,sign_in,logo,url,band,adult,first_seen,checked,listed) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (k, name, desc, cat, json.dumps(offers, ensure_ascii=False), _s(L.get("sells_to"), 20), cc, src,
             _s((_l(hm.get("city")) or [""])[0], 60), _s(hm.get("lang"), 10), _s(hm.get("currency"), 3), _s(hm.get("platform"), 20),
             int(f["usable"]), json.dumps(f["issues"]), f["version"], json.dumps(f["ways"], ensure_ascii=False), json.dumps(f["can"]),
             json.dumps(f["extensions"]), f["sign_in"], f["logo"], h["url"], band_of(f["rank"]), adult, first.get(k) or ts, ts, listed))
        if listed:
            n["listed"] += 1
            place = " ".join([COUNTRIES.get(cc, "").replace("|", " "), " ".join(_l(hm.get("city")))])
            about = " ".join(w.get("about", "") for w in f["ways"] if w["way"] in ("conversation", "api"))
            c.execute("INSERT INTO companies_fts(rowid,name,offers,description,headings,links,place,keywords) VALUES(?,?,?,?,?,?,?,?)",
                      (cur.lastrowid, f"{name} {k.rsplit('.', 1)[0].replace('.', ' ').replace('-', ' ')}", " . ".join(offers) + " " + CATEGORIES.get(cat, ""),
                       f"{desc} {_s(hm.get('title'), 200)} {about}", " . ".join(_s(x, 110) for x in _l(hm.get("headings"))),
                       " . ".join(_s(x, 48) for x in _l(hm.get("links"))), place, " ".join(_s(x, 40) for x in _l(L.get("keywords"))[:15])))
    st = {"built": int(time.time()), "published": published, "companies": len(got), "listed": n["listed"],
          "usable": sum(1 for f in got.values() if f["usable"]), "domain_mismatch": mismatch,
          "issues": dict(sorted(issue_n.items(), key=lambda kv: -kv[1])), "by_band": band_n,
          "versions": dict(sorted(ver_n.items(), key=lambda kv: -kv[1])[:8]),
          "last_checked": max((int(f["hit"].get("ts") or 0) for f in got.values()), default=0)}
    cnt = lambda q: {r[0]: r[1] for r in c.execute(q)}
    st["by_category"] = cnt("SELECT category, COUNT(*) FROM companies WHERE listed=1 AND category<>'' GROUP BY 1 ORDER BY 2 DESC")
    st["by_country"] = cnt("SELECT country, COUNT(*) FROM companies WHERE listed=1 AND country<>'' GROUP BY 1 ORDER BY 2 DESC")
    st["by_platform"] = cnt("SELECT platform, COUNT(*) FROM companies WHERE usable=1 GROUP BY 1 ORDER BY 2 DESC")
    st["can"] = {k: c.execute("SELECT COUNT(*) FROM companies WHERE usable=1 AND can LIKE ?", (f'%"{k}"%',)).fetchone()[0] for k in CAN}
    st["website_only"] = c.execute("SELECT COUNT(*) FROM companies WHERE usable=1 AND can='[]'").fetchone()[0]
    st["sign_in"] = cnt("SELECT sign_in, COUNT(*) FROM companies WHERE usable=1 GROUP BY 1")
    if sweep and os.path.exists(sweep):                      # who was asked, when the whole list was swept
        st["sweep"] = json.load(open(sweep, encoding="utf-8"))
    c.execute("INSERT INTO meta VALUES('stats',?)", (json.dumps(st),))
    c.execute("INSERT INTO companies_fts(companies_fts) VALUES('optimize')")
    c.commit()
    c.execute("VACUUM")
    c.close()
    return st


# ------------------------------------------------------------------ serving

_tls = threading.local()


def conn() -> sqlite3.Connection | None:
    """This thread's read-only connection, reopened when a new file was swapped in."""
    try:
        s = DB.stat()
    except OSError:
        return None
    sig = (s.st_ino, s.st_mtime_ns)
    if getattr(_tls, "sig", None) != sig:
        old = getattr(_tls, "c", None)
        if old is not None:
            old.close()
        _tls.c = sqlite3.connect(f"file:{DB}?mode=ro&immutable=1", uri=True, check_same_thread=False)
        _tls.c.row_factory = sqlite3.Row
        _tls.sig = sig
    return _tls.c


def stats() -> dict | None:
    c = conn()
    r = c.execute("SELECT v FROM meta WHERE k='stats'").fetchone() if c else None
    return json.loads(r[0]) if r else None


def _public(r, full: bool = False) -> dict:
    cc = r["country"]
    out = {"name": r["name"], "domain": r["domain"], "description": r["description"], "website": f"https://{r['domain']}/",
           "category": r["category"] or None, "offers": json.loads(r["offers"] or "[]"),
           "location": {"country": cc, "city": r["city"] or None, "from": r["country_from"]} if cc else None,
           "can": json.loads(r["can"]), "start": json.loads(r["ways"]), "signIn": r["sign_in"],
           "file": r["url"], "protocolVersion": r["version"] or None,
           "checked": time.strftime("%Y-%m-%d", time.gmtime(r["checked"]))}
    if full:
        out |= {"extensions": json.loads(r["extensions"] or "[]"), "issues": json.loads(r["issues"] or "[]"),
                "usable": bool(r["usable"]), "language": r["lang"] or None, "platform": r["platform"] or None,
                "firstSeen": time.strftime("%Y-%m-%d", time.gmtime(r["first_seen"])),
                "readByModel": ["category", "offers"]}
    return out


def _stem(w: str) -> str:
    w = w.lower().replace("’", "'").removesuffix("'s")
    for e in ("ing", "ies", "es", "s", "ed"):
        if w.endswith(e) and len(w) - len(e) >= 3:
            return w[:-len(e)] + ("y" if e == "ies" else "")
    return w.removesuffix("e") if len(w) > 4 else w


def _segments(r):
    """Each offer as a set of word stems, then the description and the name as a whole, which count a little less."""
    for o in json.loads(r["offers"] or "[]"):
        yield {_stem(w) for w in _WORD.findall(o)}, 1.0
    yield {_stem(w) for w in _WORD.findall(f"{r['name']} {r['description'] or ''}")}, 0.85


def terms_of(task: str) -> list[str]:
    words = [w.lower() for w in _WORD.findall(task or "")]
    keep = [w for w in words if w not in STOP and (len(w) > 1 or w.isdigit())]
    return list(dict.fromkeys(keep or words))[:14]


_LINK = set("for to in every as with at on near after before during für fuer para pour per als zu jeden cada chaque ogni".split())


def circumstance(task: str) -> set[str]:
    """Words that say for whom or when, not what: "mother" in "send flowers to my mother". They count less."""
    words = [w.lower() for w in _WORD.findall(task or "")]
    main = False
    for i, w in enumerate(words):
        if w in _LINK and main:
            return {x for x in words[i + 1:] if x not in STOP} - set(words[:i])
        main = main or (w not in STOP and w not in _VERB)
    return set()


def place_in(task: str) -> tuple[str, str]:
    """A country written into the task ("running shoes in Germany"), and the task without it."""
    t = task or ""
    for name in sorted(_NAME2CC, key=len, reverse=True):
        if len(name) < 4 and name not in ("uk", "usa", "uae"):
            continue                                         # "us" and "in" are words first
        m = re.search(rf"(?:\b(?:in|from|to|within|near)\s+)?(?:the\s+)?\b{re.escape(name)}\b", t, re.I)
        if m:
            return _NAME2CC[name], (t[:m.start()] + " " + t[m.end():]).strip()
    return "", t


def search(task: str, country: str = "", can: list[str] | None = None, category: str = "", limit: int = 10) -> dict:
    c = conn()
    if c is None:
        return {"task": task, "results": [], "note": "the company index is not built yet"}
    cc = country_code(country)
    rest = task
    if not cc:
        cc, rest = place_in(task)
    terms = terms_of(rest)
    where, args = ["co.listed=1"], []
    for k in can or []:
        if k in CAN:
            where.append("co.can LIKE ?")
            args.append(f'%"{k}"%')
    if category in CATEGORIES:
        where.append("co.category=?")
        args.append(category)
    if not terms:
        q = f"SELECT co.*, 0.0 AS bm FROM companies co WHERE {' AND '.join(where)}" + (" AND co.country=?" if cc else "") + " ORDER BY co.id LIMIT ?"
        rows = c.execute(q, (*args, *([cc] if cc else []), limit)).fetchall()
        return {"task": task, "country": cc or None, "results": [_public(r) for r in rows]}
    # Which of the task's words does each candidate really contain? Rare words count for more.
    total = c.execute("SELECT COUNT(*) FROM companies WHERE listed=1").fetchone()[0] or 1
    match, says = {}, {}
    for t in terms:
        match[t] = {r[0] for r in c.execute("SELECT rowid FROM companies_fts WHERE companies_fts MATCH ?", (f'"{t}"',))}
        says[t] = {r[0] for r in c.execute("SELECT rowid FROM companies_fts WHERE companies_fts MATCH ?", (f'{_SAYS} : "{t}"',))}
    side = circumstance(rest)
    idf = {t: math.log(1 + total / (1 + len(m))) * (SIDE if t in side else 1) for t, m in match.items()}
    known = [t for t in terms if match[t]]
    if not known:
        return {"task": task, "country": cc or None, "results": [], "note": "no company in the index uses any of these words"}
    rows = c.execute(
        f"SELECT co.*, bm25(companies_fts, {_WEIGHTS}) AS bm FROM companies_fts JOIN companies co ON co.id=companies_fts.rowid "
        f"WHERE companies_fts MATCH ? AND {' AND '.join(where)} ORDER BY bm LIMIT 400",
        (" OR ".join(f'"{t}"' for t in known), *args)).fetchall()
    if not rows:
        return {"task": task, "country": cc or None, "results": []}
    best = -min(r["bm"] for r in rows) or 1.0
    mass = sum(idf.values()) or 1.0
    scored = []
    stems = {_stem(t): w for t, w in idf.items()}
    for r in rows:
        cov = sum(idf[t] * (1 if r["id"] in says[t] else WEAK) for t in known if r["id"] in match[t]) / mass
        # The words have to meet in one place: "business" in one offer and "account" in a menu do not open a business account.
        near = max((sum(w for t, w in stems.items() if t in seg) * f for seg, f in _segments(r)), default=0.0) / mass
        cov = (1 - NEAR) * cov + NEAR * min(1.0, near)
        here = 0 if not cc else (1 if r["country"] == cc else (-1 if r["country"] else 0))
        scored.append((0.62 * cov + 0.38 * (-r["bm"] / best) + 0.22 * here, cov, here, r))
    scored.sort(key=lambda x: (-x[0], x[3]["domain"]))
    top = scored[0][1]
    out = []
    for s, cov, here, r in scored:
        if cov < MIN_MATCH or cov < 0.5 * top:
            continue                                         # one common word in common is not a match
        out.append({**_public(r), "match": round(cov, 2), **({"inCountry": here == 1 if here else None} if cc else {})})
        if len(out) >= limit:
            break
    missing = [t for t in terms if not match[t]]
    note = {} if out else {"note": "no company in the index covers enough of this task; nothing is better than a wrong company"}
    if cc and out and not any(x.get("inCountry") for x in out):
        note = {"note": f"none of these companies is known to be in {cc}; ask whether they serve it"}
    return {"task": task, "country": cc or None, "results": out, **note, **({"wordsNotFound": missing} if missing else {})}


def get(domain: str) -> dict | None:
    c = conn()
    if c is None:
        return None
    d = (domain or "").strip().lower()
    r = c.execute("SELECT * FROM companies WHERE domain IN (?,?,?) ORDER BY usable DESC LIMIT 1",
                  (d, "www." + d, d.removeprefix("www."))).fetchone()
    return _public(r, full=True) | {"listed": bool(r["listed"]), "adult": bool(r["adult"])} if r else None


def similar(domain: str, limit: int = 6) -> list[dict]:
    """Companies that offer the same things, by the words of this one's own offers."""
    me = get(domain)
    if not me or not me["offers"]:
        return []
    got = search(" ".join(me["offers"][:3]), country="", category=me["category"] or "", limit=limit + 1)["results"]
    return [x for x in got if x["domain"] != me["domain"]][:limit]


def listed_domains(category: str = "", country: str = "", limit: int = 100000, offset: int = 0) -> list[sqlite3.Row]:
    c = conn()
    if c is None:
        return []
    w, a = "listed=1", []
    if category:
        w += " AND category=?"; a.append(category)
    if country:
        w += " AND country=?"; a.append(country)
    return c.execute(f"SELECT domain, name, description, category, country, can, checked FROM companies WHERE {w} "
                     "ORDER BY lower(name), domain LIMIT ? OFFSET ?", (*a, limit, offset)).fetchall()


NOTE = ("match says how much of the task the company's own text covers, from 0 to 1. It is relevance only, never a trust or quality "
        "rating, and nobody can pay to change it. Read the company's file before calling: it is the authority on how to start.")


def main(argv: list[str]) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="python -m app.companies")
    ap.add_argument("cmd", choices=["build", "search"])
    ap.add_argument("arg")
    ap.add_argument("--hits", nargs="*", default=[])
    ap.add_argument("--labels", default="")
    ap.add_argument("--ranks", default="")
    ap.add_argument("--previous", default="")
    ap.add_argument("--sweep", default="")
    a = ap.parse_args(argv[1:])
    if a.cmd == "build":
        hits = [p for g in a.hits for p in sorted(glob.glob(g))]
        print(json.dumps(build(a.arg, hits, a.labels, a.ranks, a.previous, a.sweep), ensure_ascii=False))
    else:
        for r in search(a.arg)["results"]:
            print(r["match"], r["domain"], "|", r["name"], "|", (r["description"] or "")[:90])
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
