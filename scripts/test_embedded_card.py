"""An entry may carry its card in `data`; its endpoint must still be found. python -m scripts.test_embedded_card"""
from app.normalize import embedded_endpoint as ep

MCP = "application/mcp-server-card+json"


def test_endpoints():
    assert ep({"type": MCP, "data": {"remotes": [{"type": "streamable-http", "url": "https://a.example/mcp"}]}}) == "https://a.example/mcp"
    assert ep({"type": "application/a2a-agent-card+json", "data": {"url": "https://a.example/a2a"}}) == "https://a.example/a2a"


def test_nothing_usable():
    for d in (None, "text", [], {}, {"remotes": "x"}, {"remotes": [None, {"url": 5}, {"url": "file:///etc/passwd"}]}):
        assert ep({"type": MCP, "data": d}) is None
    assert ep({"type": "text/html", "data": {"url": "https://a.example/"}}) is None


if __name__ == "__main__":
    for n, f in list(globals().items()):
        if n.startswith("test_"):
            f(); print("ok", n)
