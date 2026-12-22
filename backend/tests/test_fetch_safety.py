"""Problem 3: a web page must not be able to use the server to read private data.

A small "attacker" site and a small "internal" service run on this machine. The app is
only ever given the attacker's address, as if it had come back from a web search.
"""
from __future__ import annotations

import http.server
import threading
import time
import zlib

import pytest

from agent import scraper
from utils.llm import CostTracker

SECRET = "INTERNAL-SECRET-4417"
PRIVATE_PAGE = f"<html><body><p>{'Internal settings page. ' * 20} {SECRET}</p></body></html>"


class Site:
    """A local web server. `routes` maps a path to (status, headers, body)."""

    def __init__(self, routes):
        site = self
        self.requests: list[str] = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                site.requests.append(self.path)
                status, headers, body = routes.get(self.path.split("?")[0], (404, {}, b""))
                self.send_response(status)
                for k, v in headers.items():
                    self.send_header(k, v)
                self.end_headers()
                try:
                    for part in [body] if isinstance(body, bytes) else body():
                        self.wfile.write(part)
                except (BrokenPipeError, ConnectionResetError):
                    pass

            def log_message(self, *_):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_port
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


HTML = {"Content-Type": "text/html"}
ARTICLE = (
    "<html><head><title>Fine</title></head><body><article><p>"
    + "A normal public article about databases. " * 20
    + "</p></article></body></html>"
)


def endless():
    yield b"<html><body><p>"
    for _ in range(3_000):  # about 200 MB
        yield b"x" * 65_536


def gzip_bomb() -> bytes:
    """About 300 KB of gzip that unpacks to 300 MB."""
    pack = zlib.compressobj(wbits=zlib.MAX_WBITS | 16)
    return b"".join(pack.compress(b"x" * 1_000_000) for _ in range(300)) + pack.flush()


@pytest.fixture
def internal():
    site = Site({"/secret": (200, HTML, PRIVATE_PAGE.encode())})
    yield site
    site.close()


@pytest.fixture
def attacker(internal, monkeypatch):
    secret_url = f"http://127.0.0.1:{internal.port}/secret"
    script = f"<html><body><script>location.href = '{secret_url}';</script></body></html>"
    many_ways = f"""<html><body>
        <img src="{secret_url}?img"><iframe src="{secret_url}?iframe"></iframe>
        <link rel="stylesheet" href="{secret_url}?css"><script src="{secret_url}?script"></script>
        <script>
            fetch("{secret_url}?fetch", {{mode: "no-cors"}}).catch(() => 0);
            new WebSocket("{secret_url}?socket".replace("http", "ws"));
            window.open("{secret_url}?popup");
        </script></body></html>"""

    # A page like many modern ones: empty until its script has loaded the text.
    app_page = '<html><body><div id="app"></div><script src="app.js"></script></body></html>'
    app_script = """fetch("text.json").then(r => r.json()).then(t => {
        document.getElementById("app").innerHTML = "<article><p>" + t + "</p></article>";
    });"""
    app_text = '"' + "Text that a script put on the page. " * 20 + '"'

    facts = "<div><span>Python</span><span><i></i>3,323</span><span>6 months ago</span></div>"
    tool_list = f"<html><body><article><p>{'A list of tools. ' * 20}</p>{facts}</article></body></html>"

    robot_check = f"<html><body><p>{'Please confirm that you are human. ' * 20}</p></body></html>"

    site = Site({
        "/article": (200, HTML, ARTICLE.encode()),
        "/list": (200, HTML, tool_list.encode()),
        "/robot-check": (403, HTML, robot_check.encode()),
        "/app/": (200, HTML, app_page.encode()),
        "/app/app.js": (200, {"Content-Type": "text/javascript"}, app_script.encode()),
        "/app/text.json": (200, {"Content-Type": "application/json"}, app_text.encode()),
        "/moved": (302, {"Location": "/app/"}, b""),
        "/redirect": (302, {"Location": secret_url}, b""),
        "/script": (200, HTML, script.encode()),
        "/many-ways": (200, HTML, many_ways.encode()),
        "/endless": (200, HTML, endless),
        "/endless-redirect": (302, {"Location": "/article"}, endless),
        "/bomb": (200, {**HTML, "Content-Encoding": "gzip"}, gzip_bomb()),
        "/titles": (200, HTML, b"<title>" * 10_000),
    })

    # "localhost" plays the attacker's public site. Only that name is let through; the
    # internal service, at 127.0.0.1, must still be refused by the real check.
    try:
        from utils import safe_fetch
    except ImportError:
        pass  # the original code has no check at all
    else:
        real = safe_fetch.resolve_public

        async def resolve(host: str, port: int) -> str:
            if host == "localhost" and port == site.port:
                return "127.0.0.1"
            return await real(host, port)

        monkeypatch.setattr(safe_fetch, "resolve_public", resolve)
        monkeypatch.setattr(
            safe_fetch, "ALLOWED_PORTS", {80, 443, site.port, internal.port}
        )
    yield site
    site.close()


async def read(url: str, *, browser: bool = False) -> str:
    pages = await scraper.scrape_urls(
        [url], CostTracker(), None, use_playwright_fallback=browser
    )
    return " ".join(p.content for p in pages)


async def test_a_normal_page_is_still_read(attacker):
    assert "normal public article" in await read(f"http://localhost:{attacker.port}/article")


@pytest.mark.parametrize("path", ["/app/", "/app/?q=a|b'c", "/moved"])
async def test_a_page_built_by_a_script_is_still_read(attacker, path):
    pytest.importorskip("playwright")
    text = await read(f"http://localhost:{attacker.port}{path}", browser=True)
    assert "Text that a script put on the page." in text


async def test_a_redirect_cannot_reach_a_private_address(attacker, internal):
    text = await read(f"http://localhost:{attacker.port}/redirect")
    assert SECRET not in text
    assert "/secret" not in internal.requests


async def test_a_script_cannot_reach_a_private_address(attacker, internal):
    """The fallback opens pages in a real browser, which follows links by itself."""
    pytest.importorskip("playwright")
    text = await read(f"http://localhost:{attacker.port}/script", browser=True)
    assert SECRET not in text
    assert "/secret" not in internal.requests


async def test_a_page_cannot_contact_a_private_address_in_any_other_way(attacker, internal):
    pytest.importorskip("playwright")
    await read(f"http://localhost:{attacker.port}/many-ways", browser=True)
    assert internal.requests == []


@pytest.mark.parametrize("path", ["/endless", "/endless-redirect", "/bomb"])
async def test_a_huge_page_does_not_fill_memory(attacker, path):
    import tracemalloc

    tracemalloc.start()
    try:
        await read(f"http://localhost:{attacker.port}{path}")
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 60 * 1024 * 1024


async def test_a_small_page_cannot_freeze_the_app(attacker):
    """70 KB took the original 3 seconds, and four times as long for each doubling."""
    started = time.monotonic()
    await read(f"http://localhost:{attacker.port}/titles")
    assert time.monotonic() - started < 1
