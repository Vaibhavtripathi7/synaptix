"""The static site: the landing page at /, the app at /app/."""

import mimetypes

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


async def test_the_landing_page_and_the_app_are_both_served():
    landing, app_page = await _get("/"), await _get("/app/")
    assert "See the page the answer came from" in landing.text
    assert 'id="ask-form"' in app_page.text
