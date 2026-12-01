"""The static site: the landing page at /, the app at /app/."""

import mimetypes

import httpx

from app import main


async def test_webp_images_are_served_as_images(monkeypatch):
    """The slim Python image has no /etc/mime.types and Python 3.12 doesn't know .webp, so the
    landing page's page images went out as application/octet-stream (2026-12-02)."""
    monkeypatch.setattr(mimetypes, "inited", False)
    mimetypes.init(files=[])  # only Python's built-in table, as in the container
    main.register_web_types()
    transport = httpx.ASGITransport(app=main.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
        r = await client.get("/media/recorded/d96012c0-p5-1.webp")
    mimetypes.init()  # put the full table back for other tests
    assert r.status_code == 200
    assert r.headers["content-type"] == "image/webp"


async def test_the_landing_page_and_the_app_are_both_served():
    transport = httpx.ASGITransport(app=main.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
        landing, app_page = await client.get("/"), await client.get("/app/")
    assert "See the page the answer came from" in landing.text
    assert 'id="ask-form"' in app_page.text
