"""The static site: the landing page at /, the app at /app/."""

import mimetypes
import re
from pathlib import Path

import httpx

from app import main


async def _get(path: str) -> httpx.Response:
    transport = httpx.ASGITransport(app=main.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
        return await client.get(path)


async def test_webp_images_are_served_as_images(monkeypatch):
    """The server's Python (3.12.16, slim image) has no .webp in its type table."""
    mimetypes.init()
    monkeypatch.delitem(mimetypes._db.types_map[True], ".webp", raising=False)
    main.register_web_types()
    r = await _get("/media/recorded/d96012c0-p5-1.webp")
    assert r.status_code == 200
    assert r.headers["content-type"] == "image/webp"


async def test_self_hosted_fonts_are_served_as_fonts(monkeypatch):
    """The same image's Python maps .woff2 to nothing, which would send the fonts as text/plain."""
    mimetypes.init()
    monkeypatch.delitem(mimetypes._db.types_map[True], ".woff2", raising=False)
    main.register_web_types()
    r = await _get("/fonts/michroma-normal.woff2")
    assert r.status_code == 200
    assert r.headers["content-type"] == "font/woff2"


def test_the_csp_lets_the_page_load_its_own_fonts():
    """font-src replaces default-src for fonts, so 'self' has to be listed there by name."""
    caddyfile = (Path(__file__).parents[1] / "deploy" / "Caddyfile").read_text()
    csp = re.search(r'Content-Security-Policy "([^"]+)"', caddyfile).group(1)
    directives = dict(d.strip().split(" ", 1) for d in csp.split(";"))
    assert "'self'" in directives["font-src"].split()


def test_pages_load_their_own_css_and_js_by_version():
    """The server sends no cache headers, so a browser may reuse yesterday's stylesheet with
    today's HTML. A version in the URL makes every release fetch fresh copies."""
    web = Path(__file__).parents[1] / "web"
    for page in (web / "index.html", web / "app" / "index.html"):
        refs = re.findall(r'(?:href|src)="([^"]+\.(?:css|js|mjs)[^"]*)"', page.read_text())
        own = [r for r in refs if not r.startswith("http")]
        assert own and all("?v=" in r for r in own), (page.name, own)


def test_pages_load_their_own_css_and_js_by_version():
    """The server sends no cache headers, so a browser may reuse yesterday's stylesheet with
    today's HTML. A version in the URL makes every release fetch fresh copies."""
    web = Path(__file__).parents[1] / "web"
    for page in (web / "index.html", web / "app" / "index.html"):
        refs = re.findall(r'(?:href|src)="([^"]+\.(?:css|js|mjs)[^"]*)"', page.read_text())
        own = [r for r in refs if not r.startswith("http")]
        assert own and all("?v=" in r for r in own), (page.name, own)


async def test_the_landing_page_and_the_app_are_both_served():
    landing, app_page = await _get("/"), await _get("/app/")
    assert "See the page the answer came from" in landing.text
    assert 'id="ask-form"' in app_page.text
