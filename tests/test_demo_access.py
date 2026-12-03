"""Invite links end to end: who pays for a request, and what a link may read.

The rules: a caller's own key always pays and charges no pass. Without one, a valid pass pays
with the demo key and is charged. The demo key is never used without a pass. A pass can read
the sample library (one designated workspace) but not change it, and nothing else."""

import hashlib
import secrets
from datetime import UTC, datetime, timedelta

import httpx
import pymupdf
import pytest
from pydantic import SecretStr
from sqlalchemy import delete, select, text, update

from app import passes
from app.api.demo import DemoBudget
from app.core.settings import get_settings
from app.db.models import DemoPass
from app.db.session import SessionLocal
from app.main import app
from app.rag import answer as answer_module
from tests.fake_gemini import quota_error
from tests.test_e2e import KEY, _run_queued, api  # noqa: F401  (api is a fixture)

DEMO_KEY = "AIzaTEST-demo-key-00000000000000000000"
QUESTION = {"question": "What drove revenue growth?"}


def _sha(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


@pytest.fixture
async def demo(api, redis, small_pdf, monkeypatch):  # noqa: F811
    """A sample library with one ready document, a pass, and settings that use them."""
    library = secrets.token_urlsafe(32)
    settings = get_settings().model_copy(
        update={
            "google_api_key": None,  # as in production: the server has no key of its own
            "demo_workspace": _sha(library),
            "demo_gemini_key": SecretStr(DEMO_KEY),
            "demo_daily_units": 100,
            "expand_timeout_s": 0.2,
            "rerank_timeout_s": 0.2,
            "answer_first_token_timeout_s": 0.2,
            "llm_wait_on_rate_limit": False,
        }
    )
    app.dependency_overrides[get_settings] = lambda: settings
    monkeypatch.setattr(answer_module, "get_settings", lambda: settings)
    answer_module.answerer_for.cache_clear()
    app.state.demo_budget = DemoBudget(redis)
    await redis.delete(*[k async for k in redis.scan_iter("demo:units:*")] or ["-"])

    r = await api.post(
        "/api/v1/documents",
        files={"file": ("sample.pdf", small_pdf, "application/pdf")},
        headers={"x-workspace": library},
    )
    assert r.status_code == 202, r.text
    await _run_queued(api)
    async with SessionLocal() as s:
        code = await passes.create_pass(s, "test-demo-" + secrets.token_hex(3), questions=5)

    class Demo:
        pass

    d = Demo()
    d.settings, d.library, d.code, d.sample_id = settings, library, code, r.json()["id"]
    d.client = lambda **h: _client(api, h)
    d.visitor = {"x-workspace": secrets.token_urlsafe(32), "x-demo-pass": code}
    yield d

    app.dependency_overrides.clear()
    answer_module.answerer_for.cache_clear()
    async with SessionLocal() as s:
        await s.execute(text("delete from documents where workspace_id = :w"), {"w": _sha(library)})
        for h in (d.visitor["x-workspace"],):
            await s.execute(text("delete from documents where workspace_id = :w"), {"w": _sha(h)})
        await s.execute(delete(DemoPass).where(DemoPass.label.startswith("test-demo-")))
        await s.commit()


def _client(api, headers: dict) -> httpx.AsyncClient:  # noqa: F811
    """A client with exactly these identity headers (the shared fixture always sends a key)."""
    return httpx.AsyncClient(transport=api._transport, base_url="http://t", headers=headers)


async def _used(code: str) -> tuple[int, int]:
    async with SessionLocal() as s:
        row = await s.scalar(select(DemoPass).where(DemoPass.code_hash == passes.hash_code(code)))
        return row.questions_used, row.uploads_used


def _keys(fake_gemini) -> set[str]:
    return {c.key for c in fake_gemini.calls}


async def test_no_key_and_no_pass_is_refused(demo, fake_gemini):
    fake_gemini.calls.clear()
    async with demo.client(**{"x-workspace": secrets.token_urlsafe(32)}) as c:
        r = await c.post("/api/v1/query", json=QUESTION)
    assert r.status_code == 400, r.text
    assert fake_gemini.calls == []


async def test_a_pass_holder_is_answered_on_the_demo_key(demo, fake_gemini):
    fake_gemini.calls.clear()
    async with demo.client(**demo.visitor) as c:
        r = await c.post("/api/v1/query", json=QUESTION | {"document_ids": [demo.sample_id]})
    assert r.status_code == 200, r.text
    assert _keys(fake_gemini) == {DEMO_KEY}
    assert await _used(demo.code) == (1, 0)


async def test_a_users_own_key_is_never_charged_to_their_pass(demo, fake_gemini):
    fake_gemini.calls.clear()
    async with demo.client(**demo.visitor, **{"x-gemini-key": KEY}) as c:
        r = await c.post("/api/v1/query", json=QUESTION | {"document_ids": [demo.sample_id]})
    assert r.status_code == 200, r.text
    assert _keys(fake_gemini) == {KEY}
    assert await _used(demo.code) == (0, 0)


async def test_a_pass_reads_the_sample_library_but_cannot_delete_it(demo):
    async with demo.client(**demo.visitor) as c:
        listed = (await c.get("/api/v1/documents")).json()
        assert [(d["id"], d["shared"]) for d in listed] == [(demo.sample_id, True)]
        assert (await c.get(f"/api/v1/documents/{demo.sample_id}/file")).status_code == 200
        assert (await c.delete(f"/api/v1/documents/{demo.sample_id}")).status_code == 404
    async with demo.client(**{"x-workspace": demo.library, "x-gemini-key": KEY}) as owner:
        assert (await owner.get(f"/api/v1/documents/{demo.sample_id}")).status_code == 200


async def test_the_sample_marker_travels_with_the_document(demo):
    async with SessionLocal() as s:
        await s.execute(
            text("update documents set meta = meta || :m where id = :i"),
            {"m": '{"sample": {"source": "notes", "questions": ["q?"]}}', "i": demo.sample_id},
        )
        await s.commit()
    async with demo.client(**demo.visitor) as c:
        doc = (await c.get("/api/v1/documents")).json()[0]
    assert doc["sample"] == {"source": "notes", "questions": ["q?"]}


async def test_a_pass_cannot_reach_another_workspace(demo, api, small_pdf):  # noqa: F811
    other = await api.post(
        "/api/v1/documents", files={"file": ("x.pdf", small_pdf, "application/pdf")}
    )
    async with demo.client(**demo.visitor) as c:
        r = await c.get(f"/api/v1/documents/{other.json()['id']}")
    assert r.status_code == 404


async def test_without_a_pass_the_sample_library_is_invisible(demo):
    async with demo.client(**{"x-workspace": secrets.token_urlsafe(32), "x-gemini-key": KEY}) as c:
        assert (await c.get("/api/v1/documents")).json() == []
        assert (await c.get(f"/api/v1/documents/{demo.sample_id}")).status_code == 404


async def test_an_expired_pass_is_told_so(demo):
    async with SessionLocal() as s:
        await s.execute(
            update(DemoPass)
            .where(DemoPass.code_hash == passes.hash_code(demo.code))
            .values(expires_at=datetime.now(UTC) - timedelta(minutes=1))
        )
        await s.commit()
    async with demo.client(**demo.visitor) as c:
        r = await c.post("/api/v1/query", json=QUESTION)
    assert r.status_code == 403
    assert "expired" in r.json()["detail"]


async def test_a_pass_with_no_questions_left_is_told_so(demo):
    async with SessionLocal() as s:
        await s.execute(
            update(DemoPass)
            .where(DemoPass.code_hash == passes.hash_code(demo.code))
            .values(questions_used=DemoPass.questions_allowed)
        )
        await s.commit()
    async with demo.client(**demo.visitor) as c:
        r = await c.post("/api/v1/query", json=QUESTION)
    assert r.status_code == 403
    assert "no free questions left" in r.json()["detail"]


async def test_a_failed_answer_is_refunded(demo, fake_gemini):
    fake_gemini.hang = set(demo.settings.llm_fallback_models) | {demo.settings.llm_model}
    async with demo.client(**demo.visitor) as c:
        r = await c.post("/api/v1/query", json=QUESTION)
    assert r.status_code == 504, r.text
    assert await _used(demo.code) == (0, 0)


async def test_an_exhausted_demo_key_is_explained_and_refunded(demo, fake_gemini):
    for model in [demo.settings.llm_model, *demo.settings.llm_fallback_models]:
        fake_gemini.script[model] = [quota_error("Day") for _ in range(5)]
    async with demo.client(**demo.visitor) as c:
        r = await c.post("/api/v1/query", json=QUESTION)
    assert r.status_code == 429, r.text
    assert "reset at 13:30 IST" in r.json()["detail"]
    assert await _used(demo.code) == (0, 0)


async def test_the_daily_backstop_stops_demo_spending(demo, monkeypatch):
    monkeypatch.setattr(demo.settings, "demo_daily_units", 1)
    async with demo.client(**demo.visitor) as c:
        assert (await c.post("/api/v1/query", json=QUESTION)).status_code == 200
        second = await c.post("/api/v1/query", json={"question": "Who reported the costs?"})
        assert second.status_code == 429
        assert "today's free questions are used up" in second.json()["detail"]
    assert await _used(demo.code) == (1, 0)
    async with demo.client(**demo.visitor, **{"x-gemini-key": KEY}) as c:
        r = await c.post("/api/v1/query", json={"question": "Who reported the costs?"})
    assert r.status_code == 200


def _pdf(pages: int) -> bytes:
    doc = pymupdf.open()
    for i in range(pages):
        doc.new_page().insert_text((72, 72), f"page {i} of a long upload")
    return doc.tobytes()


async def test_a_pass_upload_over_its_page_cap_is_refused(demo):
    async with demo.client(**demo.visitor) as c:
        r = await c.post(
            "/api/v1/documents", files={"file": ("big.pdf", _pdf(21), "application/pdf")}
        )
    assert r.status_code == 413
    assert "20 pages" in r.json()["detail"]
    assert await _used(demo.code) == (0, 0)


async def test_a_pass_upload_is_queued_with_the_demo_key(demo, api):  # noqa: F811
    async with demo.client(**demo.visitor) as c:
        r = await c.post(
            "/api/v1/documents", files={"file": ("mine.pdf", _pdf(3), "application/pdf")}
        )
    assert r.status_code == 202, r.text
    name, args, _ = app.state.queue.jobs[-1]
    assert name == "ingest" and args[1].get_secret_value() == DEMO_KEY
    assert await _used(demo.code) == (0, 1)


async def test_pass_status_reports_whats_left(demo):
    async with demo.client(**demo.visitor) as c:
        await c.post("/api/v1/query", json=QUESTION)
        status = (await c.get("/api/v1/pass")).json()
    assert status["questions_left"] == 4
    assert status["questions_allowed"] == 5  # the app shows "4 / 5"
    assert status["uploads_left"] == 1
    assert status["max_upload_pages"] == 20
    assert "expires_at" in status and "label" in status
    async with demo.client(**{"x-workspace": secrets.token_urlsafe(32)}) as c:
        assert (await c.get("/api/v1/pass")).status_code == 404


@pytest.fixture
async def shared_cache(demo, redis):
    """The answer cache switched on (the shared fixture turns it off to exercise the model)."""
    from app.rag.cache import AnswerCache

    app.state.answer_cache = AnswerCache(redis, ttl_s=86_400)
    await redis.delete(f"lib:{demo.settings.demo_workspace}")
    yield app.state.answer_cache
    await redis.delete(f"lib:{demo.settings.demo_workspace}")


async def _second_pass() -> str:
    async with SessionLocal() as s:
        return await passes.create_pass(s, "test-demo-" + secrets.token_hex(3), questions=5)


def _visitor(code: str) -> dict:
    return {"x-workspace": secrets.token_urlsafe(32), "x-demo-pass": code}


async def test_a_sample_answer_is_shared_between_passes(demo, shared_cache):
    ask = QUESTION | {"document_ids": [demo.sample_id]}
    async with demo.client(**demo.visitor) as a:
        assert (await a.post("/api/v1/query", json=ask)).json()["cached"] is False
    other = await _second_pass()
    async with demo.client(**_visitor(other)) as b:
        second = (await b.post("/api/v1/query", json=ask)).json()
    assert second["cached"] is True
    assert await _used(other) == (0, 0)


async def test_a_sample_version_never_expires(demo, shared_cache, redis):
    async with demo.client(**demo.visitor) as c:
        await c.post("/api/v1/query", json=QUESTION | {"document_ids": [demo.sample_id]})
    assert await redis.ttl(f"lib:{demo.settings.demo_workspace}") == -1


async def test_a_question_mixing_own_and_sample_documents_is_not_shared(
    demo, shared_cache, small_pdf
):
    async def ask_with_own_document(code: str) -> dict:
        headers = _visitor(code) | {"x-gemini-key": KEY}
        async with demo.client(**headers) as c:
            r = await c.post(
                "/api/v1/documents",
                files={"file": ("own.pdf", small_pdf + b"%" + code.encode(), "application/pdf")},
            )
            await _run_queued(c)
            ids = [demo.sample_id, r.json()["id"]]
            return (await c.post("/api/v1/query", json=QUESTION | {"document_ids": ids})).json()

    assert (await ask_with_own_document(demo.code))["cached"] is False
    assert (await ask_with_own_document(await _second_pass()))["cached"] is False


async def test_ingesting_a_sample_invalidates_shared_answers(demo, shared_cache, redis):
    from app.rag.cache import invalidate_library

    ask = QUESTION | {"document_ids": [demo.sample_id]}
    async with demo.client(**demo.visitor) as c:
        await c.post("/api/v1/query", json=ask)
        await invalidate_library(redis, demo.settings.demo_workspace)  # what ingest does
        assert (await c.post("/api/v1/query", json=ask)).json()["cached"] is False


async def test_prewarm_asks_each_suggested_question_on_the_operators_key(
    demo, shared_cache, fake_gemini, tmp_path
):
    from app import admin

    async with SessionLocal() as s:
        await s.execute(
            text("update documents set meta = meta || :m where id = :i"),
            {"m": '{"sample": {"questions": ["What drove revenue growth?"]}}', "i": demo.sample_id},
        )
        await s.commit()
    key_file = tmp_path / "key"
    key_file.write_text(KEY + "\n")
    fake_gemini.calls.clear()
    asked = await admin.prewarm(
        "http://t", key_file, transport=demo.client()._transport, settings=demo.settings
    )
    assert asked == 1
    assert _keys(fake_gemini) == {KEY}, "prewarm must not spend the demo key"
    async with demo.client(**demo.visitor) as c:
        r = await c.post("/api/v1/query", json=QUESTION | {"document_ids": [demo.sample_id]})
    assert r.json()["cached"] is True
    assert await _used(demo.code) == (0, 0)


async def test_an_answer_that_cites_nothing_is_not_cached(demo, shared_cache, monkeypatch):
    """An uncited answer can't show where it came from; pinned in the shared cache it would be
    served to every visitor for a month. Recompute it next time instead (2026-12-02)."""
    from tests import fake_gemini as fake_module

    monkeypatch.setattr(fake_module, "ANSWER", "The power factor is cos theta = R/Z.")
    ask = QUESTION | {"document_ids": [demo.sample_id]}
    async with demo.client(**demo.visitor) as c:
        first = (await c.post("/api/v1/query", json=ask)).json()
        second = (await c.post("/api/v1/query", json=ask)).json()
    assert first["answer"] == "The power factor is cos theta = R/Z."
    assert second["cached"] is False
