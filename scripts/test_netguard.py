#!/usr/bin/env python3
"""Nothing a stranger names can make this service connect to a non-public address."""
import asyncio, http.server, os, sys, threading
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import httpx
from app import netguard, publisher, resolve

hits = []
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        hits.append(self.path); self.send_response(200); self.end_headers(); self.wfile.write(b"inside")
    def log_message(self, *a): pass
srv = http.server.HTTPServer(("127.0.0.1", 0), H); PORT = srv.server_port
threading.Thread(target=srv.serve_forever, daemon=True).start()

async def get(url, **k):
    async with httpx.AsyncClient(timeout=5, follow_redirects=True, **k) as c:
        return await c.get(url)

def refused(url):
    try: asyncio.run(get(url))
    except httpx.ConnectError as e: return "refused" in str(e)
    except httpx.InvalidURL: return True          # refused even earlier, by the client library
    except httpx.HTTPError as e: raise AssertionError(f"{url}: {type(e).__name__} {e}")
    return False

def t_internal_addresses_in_every_notation():
    for h in ("127.0.0.1", "localhost", "[::1]", "[::ffff:7f00:1]", "[::ffff:127.0.0.1]", "2130706433", "0x7f000001",
              "127.1", "0177.0.0.1", "0.0.0.0", "[::]", "10.0.0.1", "192.168.1.1", "169.254.169.254",
              "100.64.0.1", "[64:ff9b::7f00:1]", "[2002:7f00:1::]", "[fd00::1]", "[fe80::1]"):
        assert refused(f"http://{h}:{PORT}/x"), h
    assert not hits, hits

def t_a_redirect_cannot_reach_inside():
    class T(httpx.AsyncHTTPTransport):
        async def handle_async_request(self, r):
            if r.url.host == "public.example": return httpx.Response(302, headers={"location": f"http://[::1]:{PORT}/r"})
            return await super().handle_async_request(r)
    try: asyncio.run(get("https://public.example/", transport=T()))
    except httpx.ConnectError as e: assert "refused" in str(e), e
    else: raise AssertionError("followed a redirect inside")
    assert not hits, hits

def t_our_own_calls_still_work():
    async def go():
        with netguard.trusted(): r = await asyncio.wait_for(get(f"http://127.0.0.1:{PORT}/ours"), 5)
        return r.text
    assert asyncio.run(go()) == "inside" and hits == ["/ours"]; hits.clear()
    assert refused(f"http://127.0.0.1:{PORT}/after"), "trust leaked out of the block"

def t_public_sites_still_work():
    assert asyncio.run(get("https://cloudflare-dns.com/dns-query?name=example.com&type=A", headers={"accept": "application/dns-json"})).status_code == 200

def t_the_early_check_reads_ipv6():
    assert resolve.host_of("http://[::1]:8161/") == "::1" and resolve.host_of("https://u@Example.com:443/x") == "example.com"
    for u in ("http://[::1]:8161/", "http://[::ffff:7f00:1]:80/", "http://[::]:1/"): assert not resolve.is_safe_target(resolve.host_of(u)), u

def t_a_published_record_is_not_enough_to_claim():
    a, b = publisher.new_claim_secret(), publisher.new_claim_secret()
    assert publisher.claim_token("example.com", a) != publisher.claim_token("example.com", b)
    assert publisher.claim_token("example.com", a) == publisher.claim_token("EXAMPLE.com", a)

bad = 0
for n, f in sorted(globals().items()):
    if n.startswith("t_"):
        try: f(); print("  PASS ", n[2:])
        except Exception as e: bad += 1; print("  FAIL ", n[2:], type(e).__name__, str(e)[:200])
print("failed", bad); sys.exit(bool(bad))
