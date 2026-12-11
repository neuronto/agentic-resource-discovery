"""Site-metadata files are never indexed as agent resources (app/normalize.is_crawler_file)."""
import sys, pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from app.normalize import is_crawler_file as f

for u in ["https://x.com/llms.txt", "https://x.com/llms-full.txt", "https://x.com/sitemap.xml",
          "https://x.com/sitemap_index.xml", "https://x.com/sitemap.txt", "https://x.com/.well-known/ai.txt",
          "https://x.com/robots.txt", "https://x.com/.well-known/security.txt", "https://x.com/feed.xml",
          "https://x.com/blog/index.rss", "https://x.com/opensearch.xml"]:
    assert f(u), u
assert f("https://x.com/whatever", "application/rss+xml; charset=utf-8")
assert f("https://x.com/a", "text/llms.txt")
for u in ["https://x.com/mcp", "https://x.com/.well-known/mcp/server-card.json", "https://x.com/openapi.json",
          "https://x.com/.well-known/agent-card.json", "https://x.com/skill.md", "https://x.com/agents.md",
          "https://x.com/api/feed", "https://x.com/llms", "https://x.com/.well-known/ard.json"]:
    assert not f(u, "application/json"), u
assert not f(None, None)
print("ok: crawler files")
