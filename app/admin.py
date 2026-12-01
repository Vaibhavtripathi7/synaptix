"""Operator commands, run on the server.

    uv run python -m app.admin create alex [--questions 15] [--uploads 1] [--days 7]
    uv run python -m app.admin list
    uv run python -m app.admin revoke alex
    uv run python -m app.admin sample <document id> --source TEXT --licence TEXT --question TEXT...
        [--title TEXT]
    uv run python -m app.admin prewarm --base-url https://<host> --key-file <path to a Gemini key>

`create` prints the invite link once; the code is not stored and can't be shown again."""

import argparse
import asyncio
import secrets
import sys
import uuid
from pathlib import Path

import httpx
from sqlalchemy import select

from app import passes
from app.core.settings import Settings, get_settings
from app.db.models import DemoPass, Document
from app.db.session import SessionLocal


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m app.admin")
    sub = p.add_subparsers(dest="command", required=True)
    c = sub.add_parser("create", help="make a invite link and print its link")
    c.add_argument("label")
    c.add_argument("--questions", type=int, default=15)
    c.add_argument("--uploads", type=int, default=1)
    c.add_argument("--upload-pages", type=int, default=20)
    c.add_argument("--days", type=int, default=7)
    sub.add_parser("list", help="passes with what they have used")
    r = sub.add_parser("revoke", help="stop a pass working")
    r.add_argument("label")
    s = sub.add_parser("sample", help="mark a document as part of the sample library")
    s.add_argument("document_id", type=uuid.UUID)
    s.add_argument("--source", required=True)
    s.add_argument("--licence", required=True)
    s.add_argument("--question", action="append", required=True, dest="questions")
    s.add_argument("--title", help="replace the title the parser extracted")
    w = sub.add_parser("prewarm", help="ask every suggested sample question once")
    w.add_argument("--base-url", required=True)
    w.add_argument("--key-file", type=Path, required=True, help="a Gemini key that pays for it")
    w.add_argument("--pause", type=float, default=20.0, help="seconds between questions")
    return p


async def prewarm(
    base_url: str,
    key_file: Path,
    *,
    pause_s: float = 0.0,
    transport: httpx.AsyncBaseTransport | None = None,
    settings: Settings | None = None,
) -> int:
    """Asks each sample's suggested questions through the API, so their answers land in the
    shared cache and a visitor's first click is answered from it. The operator's own key pays
    (never the demo key), and a temporary pass, revoked afterwards, opens the sample library.
    Returns how many questions were asked."""
    settings = settings or get_settings()
    key = (await asyncio.to_thread(key_file.read_text)).strip()
    label = f"prewarm-{secrets.token_hex(3)}"
    async with SessionLocal() as session:
        code = await passes.create_pass(session, label, questions=1000, days=1)
        samples = await session.scalars(
            select(Document).where(
                Document.workspace_id == settings.demo_workspace, Document.meta.has_key("sample")
            )
        )
        work = [(d.id, q) for d in samples for q in d.meta["sample"].get("questions", [])]
    headers = {"x-workspace": secrets.token_urlsafe(32), "x-demo-pass": code, "x-gemini-key": key}
    try:
        async with httpx.AsyncClient(
            base_url=base_url, headers=headers, transport=transport, timeout=120
        ) as client:
            for i, (doc_id, question) in enumerate(work):
                if i and pause_s:
                    await asyncio.sleep(pause_s)  # free-tier keys allow a few calls a minute
                body = {"question": question, "document_ids": [str(doc_id)], "style": "standard"}
                r = await client.post("/api/v1/query", json=body)
                state = "cached" if r.is_success and r.json().get("cached") else r.status_code
                print(f"{state}  {question}")
    finally:
        async with SessionLocal() as session:
            await passes.revoke(session, label)
    return len(work)


async def run(argv: list[str]) -> None:
    args = _parser().parse_args(argv)
    async with SessionLocal() as session:
        match args.command:
            case "create":
                code = await passes.create_pass(
                    session,
                    args.label,
                    questions=args.questions,
                    uploads=args.uploads,
                    upload_pages=args.upload_pages,
                    days=args.days,
                )
                print(f"{get_settings().public_url.rstrip('/')}/app/?pass={code}")
            case "list":
                rows = await session.scalars(select(DemoPass).order_by(DemoPass.created_at))
                for p in rows:
                    state = "revoked" if p.revoked else f"expires {p.expires_at:%Y-%m-%d %H:%M}"
                    print(
                        f"{p.label:24s} questions {p.questions_used}/{p.questions_allowed}"
                        f"  uploads {p.uploads_used}/{p.uploads_allowed}  {state}"
                    )
            case "revoke":
                print(f"revoked {await passes.revoke(session, args.label)}")
            case "sample":
                doc = await session.get(Document, args.document_id)
                if doc is None:
                    sys.exit(f"no document {args.document_id}")
                sample = {"source": args.source, "licence": args.licence}
                doc.meta = {**doc.meta, "sample": sample | {"questions": args.questions}}
                doc.title = args.title or doc.title
                await session.commit()
                print(f"{doc.filename}: sample with {len(args.questions)} suggested questions")
            case "prewarm":
                await prewarm(args.base_url, args.key_file, pause_s=args.pause)


def main() -> None:
    asyncio.run(run(sys.argv[1:]))


if __name__ == "__main__":
    main()
