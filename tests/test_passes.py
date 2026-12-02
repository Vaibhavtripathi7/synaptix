"""Invite links: a link that spends the demo key, a bounded number of times, until it expires."""

import asyncio
import secrets
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import delete, select, text, update

from app import admin, passes
from app.db.models import DemoPass
from app.db.session import SessionLocal

PREFIX = "test-pass-"


@pytest.fixture
async def label(db):
    name = PREFIX + secrets.token_hex(4)
    yield name
    async with SessionLocal() as s:
        await s.execute(delete(DemoPass).where(DemoPass.label.startswith(PREFIX)))
        await s.commit()


async def _new(label: str, **kwargs) -> str:
    async with SessionLocal() as s:
        return await passes.create_pass(s, label, **kwargs)


async def _row(code: str) -> DemoPass:
    async with SessionLocal() as s:
        return await s.scalar(select(DemoPass).where(DemoPass.code_hash == passes.hash_code(code)))


async def _charge(code: str, **kwargs) -> bool:
    async with SessionLocal() as s:
        return await passes.charge(s, passes.hash_code(code), **kwargs)


async def test_a_pass_allows_exactly_its_questions_under_concurrency(label):
    code = await _new(label, questions=15)
    results = await asyncio.gather(*(_charge(code, questions=1) for _ in range(25)))
    assert results.count(True) == 15
    assert (await _row(code)).questions_used == 15


async def test_an_upload_is_charged_separately_from_questions(label):
    code = await _new(label, questions=2, uploads=1)
    assert await _charge(code, uploads=1)
    assert not await _charge(code, uploads=1)
    assert await _charge(code, questions=2)


async def test_an_expired_pass_charges_nothing(label):
    code = await _new(label)
    async with SessionLocal() as s:
        past = datetime.now(UTC) - timedelta(minutes=1)
        await s.execute(
            update(DemoPass)
            .where(DemoPass.code_hash == passes.hash_code(code))
            .values(expires_at=past)
        )
        await s.commit()
        assert await passes.valid_pass(s, passes.hash_code(code)) is None
    assert not await _charge(code, questions=1)


async def test_a_revoked_pass_charges_nothing(label):
    code = await _new(label)
    async with SessionLocal() as s:
        assert await passes.revoke(s, label) == 1
        assert await passes.valid_pass(s, passes.hash_code(code)) is None
    assert not await _charge(code, questions=1)


async def test_only_the_code_hash_is_stored(label):
    code = await _new(label)
    async with SessionLocal() as s:
        row = (
            await s.execute(text("select * from demo_passes where label = :l"), {"l": label})
        ).one()
    assert code not in " ".join(str(v) for v in row)
    assert passes.hash_code(code) in row


async def test_a_refund_returns_a_question_and_never_goes_negative(label):
    code = await _new(label, questions=1)
    assert await _charge(code, questions=1)
    async with SessionLocal() as s:
        await passes.refund(s, passes.hash_code(code), questions=1)
        await passes.refund(s, passes.hash_code(code), questions=1)
    assert (await _row(code)).questions_used == 0
    assert await _charge(code, questions=1)


async def test_the_cli_prints_a_link_and_never_the_code_again(label, capsys, monkeypatch):
    from app.core import settings as settings_module

    base = settings_module.get_settings().model_copy(update={"public_url": "https://demo.test"})
    monkeypatch.setattr(admin, "get_settings", lambda: base)
    await admin.run(["create", label, "--questions", "3", "--days", "2"])
    link = capsys.readouterr().out.strip()
    assert link.startswith("https://demo.test/app/?pass=")
    code = link.split("pass=", 1)[1]
    row = await _row(code)
    assert (row.questions_allowed, row.uploads_allowed, row.max_upload_pages) == (3, 1, 20)
    await admin.run(["list"])
    listing = capsys.readouterr().out
    assert label in listing and "0/3" in listing
    assert code not in listing


async def test_sample_marks_a_document_and_can_fix_its_title(db, capsys):
    import uuid

    from app.db.models import Document

    doc_id = uuid.uuid4()
    async with SessionLocal() as s:
        s.add(
            Document(
                id=doc_id,
                workspace_id="b" * 64,
                filename="notes.pdf",
                content_hash=secrets.token_hex(32),
                storage_key=f"{doc_id}/source.pdf",
                title="Unit 2: Single",
            )
        )
        await s.commit()
    try:
        await admin.run(
            [
                "sample",
                str(doc_id),
                "--source",
                "lecture notes",
                "--licence",
                "CC BY 4.0",
                "--question",
                "What is Q?",
                "--question",
                "Why?",
                "--title",
                "Unit 2: AC circuits",
            ]
        )
        async with SessionLocal() as s:
            doc = await s.get(Document, doc_id)
        assert doc.title == "Unit 2: AC circuits"
        assert doc.meta["sample"] == {
            "source": "lecture notes",
            "licence": "CC BY 4.0",
            "questions": ["What is Q?", "Why?"],
        }
    finally:
        async with SessionLocal() as s:
            await s.execute(delete(Document).where(Document.id == doc_id))
            await s.commit()
